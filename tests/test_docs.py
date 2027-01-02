from pathlib import Path
import re
import unittest


class DocsTest(unittest.TestCase):
    def test_operating_docs_and_prompts(self):
        root = Path(__file__).resolve().parents[1]
        prompts = root / "phalanx" / "prompts"
        sources = {path.stem: path.read_text(encoding="utf-8") for path in sorted(prompts.glob("*.md"))}
        for name, source in sources.items():
            with self.subTest(prompt=name):
                self.assertNotIn("python -m phalanx", source)

        words = {name: len(source.split()) for name, source in sources.items()}
        self.assertGreaterEqual(1650 - words["worker"], 200)
        self.assertLessEqual(words["hygiene"], 200)
        self.assertLessEqual(sum(words[name] for name in ("captain", "forwarding", "keeper", "wake")), 3170)
        self.assertEqual(sum(source.count("## PR title convention") for source in sources.values()), 1)

        paths = [root / "AGENTS.md", root / "SPEC.md"]
        for directory in (prompts, root / "docs", root / ".agents" / "skills"):
            paths.extend(path for path in directory.rglob("*") if path.is_file() and path.suffix != ".gif")
        occurrences = {}
        for path in paths:
            for line in path.read_text(encoding="utf-8").splitlines():
                if len(line.split()) >= 15:
                    occurrences.setdefault(line.strip(), set()).add(str(path.relative_to(root)))
        duplicates = {line: sorted(files) for line, files in occurrences.items() if len(files) > 1}
        self.assertEqual(duplicates, {})

        for name, limit in (("writer-operations.md", 2300), ("deployment.md", 1200),
                            ("recovery.md", 900), ("direct-path.md", 4000), ("api.md", 1800),
                            ("architecture.md", 1500), ("configuration.md", 1400),
                            ("validation-policy.md", 300), ("usage.md", 750)):
            with self.subTest(document=name):
                text = (root / "docs" / name).read_text(encoding="utf-8")
                self.assertLessEqual(len(text.split()), limit)
        decisions = (root / "docs" / "decisions.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(decisions.split()), 3000)
        self.assertNotRegex(decisions, r"\| Why \||\b[0-9a-f]{40}\b")
        numbers = [int(number) for number in re.findall(r"^\| (\d+) \|", decisions, re.MULTILINE)]
        self.assertLessEqual(max(numbers), 138, "the numbered table is closed; add a file to docs/decisions/")
        for path in (root / "docs" / "decisions").iterdir():
            with self.subTest(decision=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertRegex(path.name, r"^\d{4}-\d{2}-\d{2}-[a-z0-9-]+\.md$")
                self.assertRegex(text, r"\A# .+\n\n[\s\S]+\n\nDecided by: .+\n\Z")
                self.assertLessEqual(len(text.split()), 100)
                for target in re.findall(r"\]\(([^)#:]+)(?:#[^)]*)?\)", text):
                    self.assertTrue((path.parent / target).exists(), target)
        documents = sorted((root / "docs").rglob("*.md")) + sorted(root.glob("*.md"))
        continuity_sections = []
        for path in documents:
            if path.name == "decisions.md":
                continue
            text = path.read_text(encoding="utf-8")
            with self.subTest(document=str(path.relative_to(root))):
                self.assertNotRegex(text, r"/pull/\d+\b|(?<![\w`])#\d+\b")
            for heading in re.findall(r"^#{1,6} (.+)$", text, re.MULTILINE):
                if re.search(r"captain.*(?:shifts|handoff|continuity)", heading, re.IGNORECASE):
                    continuity_sections.append((path.relative_to(root).as_posix(), heading))
        self.assertEqual(continuity_sections, [("docs/direct-path.md", "Captain shifts and handoff")])
