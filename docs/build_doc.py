"""Build the styled design document from docs/design.md.

    uv run python docs/build_doc.py          # -> docs/design.html + docs/design.pdf

design.md stays the single source of truth; this script only applies the
layout (cover, numbered section badges, callouts, Mermaid diagrams) and, if
Google Chrome is installed, prints the HTML to an A4 PDF.
"""

from __future__ import annotations

import html
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

import markdown

DOCS = Path(__file__).resolve().parent
SRC, OUT_HTML, OUT_PDF = DOCS / "design.md", DOCS / "design.html", DOCS / "design.pdf"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def fix_lists(text: str) -> str:
    """Python-Markdown needs a blank line before a list and 4-space nesting; design.md is
    written GitHub-style (no blank line, 2-space nesting). Normalize without touching code."""
    out, in_code, prev = [], False, ""
    item = re.compile(r"^(\s*)([-*]|\d+\.)\s")
    for line in text.split("\n"):
        if line.startswith("```"):
            in_code = not in_code
        if not in_code:
            m = item.match(line)
            if m and m.group(1):
                line = "    " * (len(m.group(1)) // 2) + line.lstrip()
            if m and prev.strip() and not item.match(prev) and not prev.startswith("|"):
                out.append("")
        out.append(line)
        prev = line
    return "\n".join(out)


def inline_figures(html_text: str) -> str:
    """Replace <img src="figures/x.svg"> with the inline SVG, so it uses the document fonts."""
    def sub(m: re.Match) -> str:
        alt, src = m.group(1), m.group(2)
        return f'<figure class="diagram">{(DOCS / src).read_text()}<figcaption>{alt}</figcaption></figure>'

    return re.sub(r'<p><img alt="([^"]*)" src="(figures/[^"]+\.svg)" ?/?></p>', sub, html_text)


def to_html(md_text: str) -> str:
    # Drop the markdown title + status block: the cover replaces them.
    body = fix_lists(md_text.split("\n---\n", 1)[1])
    # Mermaid fences -> placeholders (so markdown doesn't escape them)
    diagrams: list[str] = []

    def keep(m):
        diagrams.append(m.group(1))
        return f"\n\nMERMAID_{len(diagrams) - 1}\n\n"

    body = re.sub(r"```mermaid\n(.*?)```", keep, body, flags=re.S)
    out = markdown.markdown(body, extensions=["tables", "fenced_code", "sane_lists"])
    for i, d in enumerate(diagrams):
        out = out.replace(f"<p>MERMAID_{i}</p>", f'<figure class="diagram"><pre class="mermaid">{html.escape(d)}</pre></figure>')
    out = inline_figures(out)
    # "## 3. Title" -> numbered badge like the assignment brief
    out = re.sub(r"<h2>(\d+)\.\s*(.*?)</h2>", r'<h2><span class="num">\1</span>\2</h2>', out)
    out = re.sub(r"<h2>(?!<span)(.*?)</h2>", r'<h2><span class="num">A</span>\1</h2>', out)
    # Links to repo files are not useful on paper: keep the text, drop the link
    out = re.sub(r'<a href="(?!http)[^"]*">(.*?)</a>', r"<span class='ref'>\1</span>", out)
    return out


TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent-ready knowledge platform — design document</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Poppins:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {{ --navy:#15173d; --purple:#5b3cf5; --pink:#ff4f79; --lav:#f1effd; --lav2:#e6e2fc;
          --rose:#fff0f3; --ink:#1d1d2b; --muted:#6b6b80; --line:#e3e1f0; }}
  @page {{ size: A4; margin: 18mm 16mm 20mm 16mm;
          @bottom-left {{ content: "Agent-ready knowledge platform · Design document"; font: 8pt Poppins, sans-serif; color: #6b6b80; }}
          @bottom-right {{ content: counter(page); font: 8pt Poppins, sans-serif; color: #6b6b80; }} }}
  @page :first {{ margin: 0; @bottom-left {{ content: none; }} @bottom-right {{ content: none; }} }}
  * {{ box-sizing: border-box; }}
  html {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  body {{ margin: 0; background: #fff; color: var(--ink); font: 10pt/1.55 Poppins, system-ui, sans-serif; }}
  .cover {{ position: relative; overflow: hidden; background: var(--navy); color: #fff; height: 297mm;
           padding: 34mm 22mm; page-break-after: always; }}
  .cover .circle {{ position: absolute; border-radius: 50%; }}
  .cover .c1 {{ width: 150mm; height: 150mm; background: var(--purple); right: -55mm; top: -70mm; }}
  .cover .c2 {{ width: 26mm; height: 26mm; background: var(--pink); right: 34mm; top: 62mm; }}
  .cover .c3 {{ width: 90mm; height: 90mm; border: 1.5mm solid rgba(255,255,255,.12); left: -30mm; bottom: -30mm; }}
  .cover .brand {{ font-weight: 600; font-size: 13pt; letter-spacing: .01em; position: relative; }}
  .cover h1 {{ position: relative; font-size: 30pt; line-height: 1.15; margin: 70mm 0 6mm; font-weight: 700; max-width: 150mm; }}
  .cover .sub {{ position: relative; font-size: 13pt; opacity: .85; max-width: 140mm; }}
  .cover .pill {{ position: relative; display: inline-block; margin-top: 10mm; background: var(--pink); padding: 2.5mm 6mm;
                 border-radius: 8mm; font-size: 10pt; }}
  .cover .meta {{ position: absolute; left: 22mm; bottom: 26mm; font-size: 9pt; opacity: .75; }}
  .cover .ideas {{ position: relative; margin-top: 18mm; max-width: 150mm; }}
  .cover .ideas div {{ border-left: 1.2mm solid var(--pink); padding: 1.5mm 0 1.5mm 5mm; margin-bottom: 3mm; font-size: 10.5pt; }}
  main {{ max-width: 178mm; margin: 0 auto; }}
  h2 {{ font-size: 17pt; font-weight: 700; color: var(--navy); margin: 0 0 5mm; display: flex; align-items: center; gap: 4mm;
        margin-top: 12mm; break-after: avoid; }}
  main > h2:first-child {{ margin-top: 0; }}
  h2 .num {{ flex: none; background: var(--purple); color: #fff; width: 10mm; height: 10mm; border-radius: 2mm;
             display: inline-flex; align-items: center; justify-content: center; font-size: 12pt; }}
  h3 {{ font-size: 11.5pt; font-weight: 600; color: var(--navy); margin: 7mm 0 2mm; break-after: avoid; }}
  p, li {{ margin: 0 0 2mm; }}
  ul, ol {{ padding-left: 6mm; margin: 0 0 3mm; }}
  li::marker {{ color: var(--purple); }}
  strong {{ font-weight: 600; color: var(--navy); }}
  code {{ font-family: ui-monospace, Menlo, monospace; font-size: 8.5pt; background: var(--lav); color: #3a2a9e;
          padding: .2mm 1.2mm; border-radius: 1mm; }}
  pre:not(.mermaid) {{ background: var(--lav); border-radius: 3mm; padding: 3mm 4mm; font-size: 8.5pt; overflow: hidden;
                      white-space: pre-wrap; break-inside: avoid; }}
  pre code {{ background: none; padding: 0; }}
  blockquote {{ margin: 3mm 0; background: var(--lav); border-left: 1.4mm solid var(--purple); padding: 3mm 5mm; border-radius: 0 3mm 3mm 0; }}
  blockquote p:last-child {{ margin: 0; }}
  table {{ width: 100%; border-collapse: collapse; margin: 2mm 0 5mm; font-size: 8.6pt; }}
  thead {{ display: table-header-group; }}
  thead th strong {{ color: #fff; }}
  thead th {{ background: var(--purple); color: #fff; font-weight: 500; text-align: left; padding: 2mm 2.5mm; }}
  td {{ padding: 1.8mm 2.5mm; border-top: .3mm solid #fff; vertical-align: top; background: var(--lav); }}
  tr {{ break-inside: avoid; }}
  tbody tr:nth-child(even) td {{ background: var(--lav2); }}
  figure.diagram {{ margin: 3mm 0 6mm; padding: 4mm; border: .3mm solid var(--line); border-radius: 3mm; text-align: center;
                   break-inside: avoid; }}
  figure.diagram svg {{ width: 100%; height: auto; max-height: 215mm; }}
  figure.diagram figcaption {{ font-size: 8pt; color: var(--muted); margin-top: 2mm; }}
  hr {{ display: none; }}
  .ref {{ color: var(--purple); }}
  @media screen {{ body {{ background: #f4f3fa; }} main {{ background: #fff; padding: 14mm 16mm; margin: 8mm auto; border-radius: 4mm; }}
                   .cover {{ height: auto; min-height: 220mm; }} h2 {{ margin-top: 12mm; }} }}
</style>
</head>
<body>
<section class="cover">
  <div class="circle c1"></div><div class="circle c2"></div><div class="circle c3"></div>
  <div class="brand">ShopFully &amp; Flipp</div>
  <h1>Agent-ready knowledge platform</h1>
  <div class="sub">Design document · AI Engineer take-home assignment · Deliverable 1</div>
  <div class="pill">Knowledge for agents that act — accurate, current, authorized</div>
  <div class="ideas">
    <div>RAG is not the core: agents work on an ontology of objects, links and typed actions</div>
    <div>AI in the pipeline produces facts with provenance; AI in the agent makes decisions</div>
    <div>Permissions are checked on read and on write; every write is re-verified at the source</div>
  </div>
  <div class="meta">Gianmarco Aiello · {today} · v1.0 · POC: github.com/GianmarcoAiello/KB_poc</div>
</section>
<main>
{body}
</main>
<script type="module">
  import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.esm.min.mjs";
  mermaid.initialize({{ startOnLoad: false, theme: "base", fontFamily: "Poppins, sans-serif",
    sequence: {{ useMaxWidth: true, actorFontSize: 15, messageFontSize: 15, noteFontSize: 14,
                 actorMargin: 12, width: 112, boxMargin: 6, messageMargin: 30, mirrorActors: false }},
    themeVariables: {{ primaryColor: "#f1effd", primaryBorderColor: "#5b3cf5", primaryTextColor: "#15173d",
      lineColor: "#5b3cf5", secondaryColor: "#fff0f3", tertiaryColor: "#ffffff", clusterBkg: "#faf9ff",
      clusterBorder: "#c9c1f7", fontSize: "13px", actorBkg: "#f1effd", actorBorder: "#5b3cf5",
      noteBkgColor: "#fff0f3", noteBorderColor: "#ff4f79" }} }});
  await mermaid.run({{ querySelector: ".mermaid" }});
  document.body.dataset.ready = "1";
</script>
</body>
</html>
"""


def main() -> None:
    body = to_html(SRC.read_text())
    OUT_HTML.write_text(TEMPLATE.format(body=body, today=date.today().strftime("%d %B %Y")))
    print(f"wrote {OUT_HTML.relative_to(DOCS.parent)}")
    if Path(CHROME).exists() or shutil.which("google-chrome"):
        exe = CHROME if Path(CHROME).exists() else shutil.which("google-chrome")
        subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                        "--virtual-time-budget=20000", "--run-all-compositor-stages-before-draw",
                        f"--print-to-pdf={OUT_PDF}", OUT_HTML.as_uri()],
                       check=True, capture_output=True)
        print(f"wrote {OUT_PDF.relative_to(DOCS.parent)}")
    else:
        print("Chrome not found: open design.html in a browser and print to PDF (A4, background graphics on).")


if __name__ == "__main__":
    main()
