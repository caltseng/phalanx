$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class PhalanxTaskArguments {
    [DllImport("shell32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern IntPtr CommandLineToArgvW(string command, out int count);
    [DllImport("kernel32.dll")]
    public static extern IntPtr LocalFree(IntPtr memory);
}
'@

function Get-Hash([string] $Value) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($sha.ComputeHash(
            [Text.Encoding]::UTF8.GetBytes($Value)))).Replace('-', '').ToLowerInvariant()
    } finally { $sha.Dispose() }
}

function Get-ArgumentsHash([string] $Command) {
    if ([string]::IsNullOrWhiteSpace($Command)) { return $null }
    $count = 0
    $pointer = [PhalanxTaskArguments]::CommandLineToArgvW($Command, [ref] $count)
    if ($pointer -eq [IntPtr]::Zero) { throw 'Cannot parse process command identity' }
    try {
        $arguments = @()
        for ($index = 1; $index -lt $count; $index++) {
            $item = [Runtime.InteropServices.Marshal]::ReadIntPtr($pointer, $index * [IntPtr]::Size)
            $arguments += [Runtime.InteropServices.Marshal]::PtrToStringUni($item)
        }
        return Get-Hash ($arguments -join "`0")
    } finally { $null = [PhalanxTaskArguments]::LocalFree($pointer) }
}

function Get-ProcessIdentity([uint32] $ProcessId) {
    $rows = @(Get-CimInstance Win32_Process -Filter ('ProcessId=' + $ProcessId) -ErrorAction Stop)
    foreach ($row in $rows) {
        $created = $null
        if ($row.CreationDate -is [DateTime]) {
            $created = $row.CreationDate.ToUniversalTime().ToFileTimeUtc()
        }
        $executable = $null
        if (-not [string]::IsNullOrWhiteSpace($row.ExecutablePath)) {
            $executable = Get-Hash ([IO.Path]::GetFullPath($row.ExecutablePath).ToLowerInvariant())
        }
        [ordered]@{
            pid = [long] $row.ProcessId
            parent = [long] $row.ParentProcessId
            created = $created
            executable_hash = $executable
            arguments_hash = Get-ArgumentsHash $row.CommandLine
        }
    }
}

function Get-TaskProof($Task, $Instances) {
    if ($Task.Definition.Actions.Count -ne 1 -or $Task.Definition.Actions.Item(1).Type -ne 0) {
        throw 'Exactly one existing executable task action is required'
    }
    if ($Instances.Count -ne 1) { throw 'Original task instance is missing or ambiguous' }
    $action = $Task.Definition.Actions.Item(1)
    $executable = [Environment]::ExpandEnvironmentVariables($action.Path)
    if (-not [IO.Path]::IsPathRooted($executable)) { throw 'Task executable must be absolute' }
    return [ordered]@{
        definition_hash = Get-Hash $Task.Xml
        security_hash = Get-Hash ($Task.GetSecurityDescriptor(7))
        instance = [string] $Instances.Item(1).InstanceGuid
        engine_pid = [long] $Instances.Item(1).EnginePID
        action_executable_hash = Get-Hash ([IO.Path]::GetFullPath($executable).ToLowerInvariant())
        action_arguments_hash = Get-ArgumentsHash ('"' + $executable + '" ' + $action.Arguments)
    }
}

function Get-TaskMatch($Task, $Proof, $Expected) {
    $exact = $true
    foreach ($name in $Proof.Keys) {
        if ($Proof[$name] -cne $Expected.$name) {
            if ($name -ne 'definition_hash') { return 'changed' }
            $exact = $false
        }
    }
    if ($exact) { return 'original' }
    if ($Task.Enabled) { return 'changed' }
    # Only the authorized stop-time disable is accepted: re-enabling the single task-level
    # Settings flag must reproduce the recorded definition byte for byte. Trigger flags differ.
    $settings = [regex]::Matches($Task.Xml, '(?s)<Settings>.*?</Settings>')
    if ($settings.Count -ne 1) { return 'changed' }
    $flags = [regex]::Matches($settings[0].Value, '<Enabled>false</Enabled>')
    if ($flags.Count -ne 1) { return 'changed' }
    # The recorded original either serialized the flag as true or omitted its default.
    foreach ($restored in @(
            $settings[0].Value.Replace('<Enabled>false</Enabled>', '<Enabled>true</Enabled>'),
            [regex]::Replace($settings[0].Value, '\s*<Enabled>false</Enabled>', ''))) {
        $candidate = $Task.Xml.Substring(0, $settings[0].Index) + $restored +
            $Task.Xml.Substring($settings[0].Index + $settings[0].Length)
        if ((Get-Hash $candidate) -ceq $Expected.definition_hash) { return 'disabled-original' }
    }
    return 'changed'
}

function Get-AuthorityHash($Task) {
    # The definition with the task-level enable flag removed: stable across the stop-time
    # disable and the operator's re-enable however Task Scheduler serializes that flag.
    $settings = [regex]::Matches($Task.Xml, '(?s)<Settings>.*?</Settings>')
    if ($settings.Count -ne 1) { return $null }
    $flag = '\s*<Enabled>(?:true|false)</Enabled>'
    if ([regex]::Matches($settings[0].Value, $flag).Count -gt 1) { return $null }
    $normalized = $Task.Xml.Substring(0, $settings[0].Index) +
        [regex]::Replace($settings[0].Value, $flag, '') +
        $Task.Xml.Substring($settings[0].Index + $settings[0].Length)
    return Get-Hash $normalized
}

try {
    $request = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $result = @{}
    if ($request.operation -eq 'processes') {
        $result.processes = @(
            foreach ($processId in $request.pids) { Get-ProcessIdentity ([uint32] $processId) }
        )
    } else {
        $service = New-Object -ComObject 'Schedule.Service'
        $service.Connect()
        $taskPath = [string] $request.task
        if (-not $taskPath.StartsWith('\') -or $taskPath.EndsWith('\')) {
            throw 'An exact absolute existing task path is required'
        }
        $task = $service.GetFolder('\').GetTask($taskPath)
        $instances = $task.GetInstances(0)
        if ($request.operation -eq 'excluded') {
            $result.task_excluded = ($instances.Count -eq 0)
            if ($null -ne $request.expected) {
                # The stopped task must still be the exact disabled definition nobody re-enabled.
                $result.task_disabled_unchanged = (-not $task.Enabled) -and
                    ((Get-Hash $task.Xml) -ceq $request.expected.definition_hash) -and
                    ((Get-Hash ($task.GetSecurityDescriptor(7))) -ceq $request.expected.security_hash)
            }
            $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction Stop |
                Where-Object { $_.LocalPort -eq [int] $request.port })
            $result.listeners = @($listeners | ForEach-Object {
                @{ pid = [long] $_.OwningProcess; port = [int] $_.LocalPort }
            })
        } elseif ($request.operation -eq 'disable') {
            $proof = Get-TaskProof $task $instances
            $match = Get-TaskMatch $task $proof $request.expected
            if ($match -eq 'changed') { throw 'Original task definition or instance changed; disable refused' }
            if ($task.Enabled) {
                # Block new trigger launches before the exact instance is stopped.
                $task.Enabled = $false
                $task = $service.GetFolder('\').GetTask($taskPath)
                $proof = Get-TaskProof $task $task.GetInstances(0)
                if ((Get-TaskMatch $task $proof $request.expected) -ne 'disabled-original') {
                    throw 'Task disable did not preserve the exact original; stop refused'
                }
            }
            $result.task = $proof
            $result.task_disabled = (-not $task.Enabled)
        } elseif ($request.operation -eq 'inspect' -or $request.operation -eq 'stop') {
            $proof = Get-TaskProof $task $instances
            if ($null -ne $request.expected -and $request.operation -eq 'inspect') {
                $result.match = Get-TaskMatch $task $proof $request.expected
            }
            if ($request.operation -eq 'inspect') {
                $result.authority_hash = Get-AuthorityHash $task
                $result.task_enabled = [bool] $task.Enabled
            }
            if ($request.operation -eq 'stop') {
                foreach ($name in $proof.Keys) {
                    if ($proof[$name] -cne $request.expected.$name) {
                        throw 'Original task definition or instance changed; stop refused'
                    }
                }
                # Stop the exact running instance, never the shared task engine.
                $instances.Item(1).Stop()
            }
            $result.task = $proof
        } else { throw 'Unknown ownership operation' }
    }
    $result | ConvertTo-Json -Depth 12 -Compress
} catch {
    # Never echo task XML, action arguments, CIM command lines or provider error text.
    [Console]::Error.WriteLine('Windows task ownership operation failed: ' + $_.Exception.GetType().FullName)
    exit 1
}
