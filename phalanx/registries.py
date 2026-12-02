"""Report whether this host can reach each package ecosystem's registry."""

from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REGISTRIES = {
    "npm": "https://registry.npmjs.org/",
    "pypi": "https://pypi.org/simple/",
    "go": "https://proxy.golang.org/",
}
FALLBACK = "docs/registry-fallback.md"


def probe(url, timeout=5):
    """Return None when the registry answers over HTTPS, else a short failure reason."""
    try:
        with urlopen(Request(url, method="HEAD", headers={"User-Agent": "phalanx-preflight"}),
                     timeout=timeout):
            return None
    except HTTPError as error:
        error.close()
        return None  # Any HTTP status proves the TLS connection succeeded.
    except Exception as error:  # noqa: BLE001 - every failure is reported, never raised
        reason = getattr(error, "reason", error)
        return f"{type(reason).__name__}: {reason}"[:200]


def check_registries(registries=REGISTRIES, check=probe):
    """Probe registries in parallel; informational only, never a delivery gate."""
    with ThreadPoolExecutor(max_workers=len(registries)) as pool:
        failures = dict(zip(registries, pool.map(check, registries.values())))
    report = {name: {"url": url, "reachable": failures[name] is None,
                     **({"error": failures[name]} if failures[name] else {})}
              for name, url in registries.items()}
    unreachable = [name for name, entry in report.items() if not entry["reachable"]]
    result = {"ecosystems": report, "unreachable": unreachable}
    if unreachable:
        result["note"] = (f"{', '.join(unreachable)} unreachable from this host. Writers can update "
                          f"dependencies and lockfiles through the CI fallback in {FALLBACK}; "
                          "tell the owner once that the host network needs fixing.")
    return result
