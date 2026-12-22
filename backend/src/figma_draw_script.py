"""A ready-to-run Figma Plugin API script that draws every call-out in one step.

Figma's agent drew our findings as built-in annotations (fixed black boxes; colours can't be
set) and slowly, shape by shape (Steve, 2026-12-22). With this script it can draw them all in a
single code run, exactly in the report's style: trap name in white on its Tenet colour, the
report's fonts and severity colours, each box beside the issue with an outline and leader line.

Presentation only. The data is embedded as JSON (json.dumps escapes everything for JS).
"""

import json

_SCRIPT = r"""
const DATA = __DATA__;
const frame = await figma.getNodeByIdAsync(DATA.frame.node_id);
if (!frame || !("width" in frame)) throw new Error("UI Traps: frame " + DATA.frame.node_id + " not found");
const S = DATA.style, C = S.colors;
async function font(family, style, fallback) {
  try { await figma.loadFontAsync({ family, style }); return { family, style }; }
  catch (e) { const f = { family: "Inter", style: fallback }; await figma.loadFontAsync(f); return f; }
}
const HEAD = await font(S.fonts.heading, "SemiBold", "Semi Bold");
const BODY = await font(S.fonts.body, "Regular", "Regular");
const BOLD = await font(S.fonts.body, "Bold", "Bold");
function rgb(h) { h = h.replace("#", ""); return { r: parseInt(h.slice(0, 2), 16) / 255, g: parseInt(h.slice(2, 4), 16) / 255, b: parseInt(h.slice(4, 6), 16) / 255 }; }
function paint(h) { return [{ type: "SOLID", color: rgb(h) }]; }
function text(str, f, size, color) {
  const t = figma.createText(); t.fontName = f; t.fontSize = size; t.characters = str || "";
  t.fills = paint(color); return t;
}
function stack(dir, gap) {
  const n = figma.createFrame(); n.layoutMode = dir; n.itemSpacing = gap; n.fills = [];
  n.primaryAxisSizingMode = "AUTO"; n.counterAxisSizingMode = "AUTO"; return n;
}
const parent = frame.parent;
const sx = frame.width / (DATA.frame.width || frame.width), sy = frame.height / (DATA.frame.height || frame.height);
const FX = frame.x, FY = frame.y, W = 320, GAP = 48;
const made = [];
const nextY = { left: FY, right: FY };
let belowX = FX;
for (const f of DATA.findings) {
  const card = figma.createFrame();
  card.name = "Trap " + String(f.trap_number).padStart(2, "0") + " · " + f.trap_name;
  card.layoutMode = "VERTICAL"; card.itemSpacing = 8;
  card.paddingTop = card.paddingBottom = card.paddingLeft = card.paddingRight = 16;
  card.primaryAxisSizingMode = "AUTO"; card.counterAxisSizingMode = "FIXED"; card.resize(W, 100);
  card.fills = paint(C.card_background); card.strokes = paint(C.card_border); card.strokeWeight = 1;
  card.cornerRadius = S.corner_radius;
  card.effects = [{ type: "DROP_SHADOW", color: { r: 0.08, g: 0.1, b: 0.14, a: 0.08 }, offset: { x: 0, y: 6 }, radius: 18, spread: 0, visible: true, blendMode: "NORMAL" }];
  // Trap name: white text on the Tenet's colour, then "Trap NN".
  const top = stack("HORIZONTAL", 8); top.counterAxisAlignItems = "CENTER";
  const pill = stack("HORIZONTAL", 0);
  pill.paddingTop = pill.paddingBottom = 5; pill.paddingLeft = pill.paddingRight = 11;
  pill.cornerRadius = 6; pill.fills = paint(f.tenet_color);
  const tn = text(f.trap_name.toUpperCase(), BOLD, 11.5, "#FFFFFF"); tn.letterSpacing = { value: 3, unit: "PERCENT" };
  pill.appendChild(tn); top.appendChild(pill);
  top.appendChild(text("Trap " + String(f.trap_number).padStart(2, "0") + (f.tenet ? " · " + f.tenet : ""), BODY, 11, C.text_faint));
  card.appendChild(top);
  const parts = [[f.headline, HEAD, 15, C.text]];
  for (const [str, fnt, size, col] of parts) { if (!str) continue; const t = text(str, fnt, size, col); card.appendChild(t); t.layoutAlign = "STRETCH"; t.textAutoResize = "HEIGHT"; }
  const meta = "Severity: " + f.severity + "  |  Confidence: " + f.confidence;
  const m = text(meta, BODY, 12.5, C.text_secondary); card.appendChild(m); m.layoutAlign = "STRETCH"; m.textAutoResize = "HEIGHT";
  const sc = S.severity_colors[f.severity]; if (sc) { const a = "Severity: ".length; m.setRangeFills(a, a + f.severity.length, paint(sc)); m.setRangeFontName(a, a + f.severity.length, BOLD); }
  for (const [label, str] of [["", f.description], ["Recommendation: ", f.recommendation]]) {
    if (!str) continue;
    const t = text(label + str, BODY, 13, C.text_secondary); card.appendChild(t); t.layoutAlign = "STRETCH"; t.textAutoResize = "HEIGHT";
    if (label) t.setRangeFontName(0, label.length, BOLD);
  }
  parent.appendChild(card); made.push(card);
  const loc = (f.locations || [])[0];
  if (!loc) {                                    // about an absence: a row under the frame
    card.x = belowX; card.y = FY + frame.height + GAP; belowX += W + 16; continue;
  }
  const bx = FX + loc.x * sx, by = FY + loc.y * sy, bw = loc.width * sx, bh = loc.height * sy;
  const side = (bx + bw / 2) < FX + frame.width / 2 ? "left" : "right";
  card.x = side === "left" ? FX - GAP - W : FX + frame.width + GAP;
  card.y = Math.max(by, nextY[side]); nextY[side] = card.y + card.height + 16;
  for (const l of f.locations) {                 // outline every place the issue appears
    const r = figma.createRectangle(); r.name = "Issue · Trap " + f.trap_number;
    r.x = FX + l.x * sx - 3; r.y = FY + l.y * sy - 3; r.resize(Math.max(1, l.width * sx + 6), Math.max(1, l.height * sy + 6));
    r.fills = []; r.strokes = paint(f.tenet_color); r.strokeWeight = 2; r.cornerRadius = 4;
    parent.appendChild(r); made.push(r);
  }
  const x1 = side === "left" ? card.x + W : card.x, y1 = card.y + 22;
  const x2 = side === "left" ? bx - 3 : bx + bw + 3, y2 = by + bh / 2;
  const v = figma.createVector(); v.name = "Leader · Trap " + f.trap_number;
  const mx = Math.min(x1, x2), my = Math.min(y1, y2);
  v.vectorPaths = [{ windingRule: "NONE", data: "M " + (x1 - mx) + " " + (y1 - my) + " L " + (x2 - mx) + " " + (y2 - my) }];
  v.x = mx; v.y = my; v.strokes = paint(f.tenet_color); v.strokeWeight = 1.5;
  parent.appendChild(v); made.push(v);
}
if (made.length) { const g = figma.group(made, parent); g.name = "UI Traps findings"; }
return "UI Traps: drew " + DATA.findings.length + " call-outs beside " + frame.name;
"""


def build_draw_script(callouts: dict) -> str:
    """The script with this analysis's call-outs embedded. Runs as the body of an async
    function (Figma's code tools run it that way), so it may use await and return."""
    return _SCRIPT.replace("__DATA__", json.dumps(callouts, ensure_ascii=False)).strip()
