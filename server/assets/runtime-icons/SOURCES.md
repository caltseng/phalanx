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

Phalanx shows each icon only, unmodified and at row size, to identify the runtime running
that work, with an accessible text name. Phalanx is not affiliated with or endorsed by
GitHub or OpenAI. Refresh a file only from the same vendor source and update this table.
