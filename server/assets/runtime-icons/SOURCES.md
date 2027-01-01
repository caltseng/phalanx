# Runtime app icons

The dashboard marks Captains and work with the real app icon of the runtime that runs
them. Files are the vendors' own app icons, copied byte-for-byte, served same-origin
under the dashboard CSP. Other runtimes keep the generic tooling glyph; don't draw
substitute marks.

| File | Runtime | Source | SHA-256 |
|---|---|---|---|
| `github-copilot-app-32.png` | `copilot-app` | GitHub Copilot app 1.7.0 for Windows (GitHub Inc.), installed `icons/32x32.png` | `3666736bfe8bb21bad302ce3605607f23b0762ba075995173bc445dea633e6a1` |
| `github-copilot-app-64.png` | `copilot-app` | Same app, `icons/64x64.png` | `9e562f7ebd6d5b7fb7436a79ddfff286aa0f5ee99a5483c70eabc5f7c0cd2b55` |
| `codex-app-32.png` | `codex` | App icon on OpenAI's Codex page, <https://openai.com/codex/> (`Blossom_4k_Icon_1.png`, rendered by OpenAI's CDN at `?w=32&fm=png`) | `29264720b127304142c9b624899b182baf1cacc71739d29a7f56fa1ac3eee05e` |
| `codex-app-64.png` | `codex` | Same asset at `?w=64&fm=png` | `56f1303a3dd8dd33b5a2ba976f4e307fa9c85f5214d699c8c89b167b11141847` |
| `claude-app-32.png` | `claude-code` | Claude desktop app 19.56994.1.0 for Windows (Anthropic, PBC; signed package `Claude`), installed `assets/Square44x44Logo.targetsize-32.png` | `e916fc58f45bf74d2a83e60cf625511bd6395abe34204305a298c2363f5a7e8c` |
| `claude-app-64.png` | `claude-code` | Same package, `assets/Square44x44Logo.targetsize-64.png` | `ffdab6e66f998a68063eef70bebada1f26a9e7818c4d499bfad344fc34905031` |

OpenAI now ships the Codex desktop app as the ChatGPT desktop app
(<https://learn.chatgpt.com/docs/app> downloads `Codex.dmg`); the icon above is the one
the Codex page shows and matches the installed Windows package `OpenAI.Codex`.

## Usage terms

- GitHub: <https://brand.github.com/foundations/logo>. GitHub, the GitHub logo and the
  Invertocat are trademarks of GitHub, Inc. The page permits an unmodified GitHub logo
  to show that a project integrates with GitHub, placed less prominently than your own
  brand, without implying affiliation or endorsement.
- OpenAI: <https://openai.com/brand/>. The OpenAI logo and ChatGPT brands are OpenAI
  trademarks. Use only where it directly relates to OpenAI services, exactly as
  provided, acknowledging OpenAI's ownership, without implying endorsement.
- Anthropic: [Trademark Guidelines](https://assets.claude.com/f7874b435aabdaee5f836e888b4439b9b56a934b.pdf)
  (effective August 1, 2024). The Claude logo is an Anthropic trademark. The guidelines
  allow use only as Anthropic permits, in materials it approves beforehand, unaltered,
  on a readable background, without implying endorsement or affiliation. No such
  approval is recorded for Phalanx; remove these files if Anthropic asks.

Phalanx shows each icon only, unmodified and at row size, to identify the runtime running
that work, with an accessible text name. Phalanx is not affiliated with or endorsed by
GitHub, OpenAI or Anthropic. Refresh a file only from the same vendor source and update this table.
