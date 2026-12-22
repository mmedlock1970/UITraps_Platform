"""Ready-to-run Figma Plugin API scripts that draw the call-outs, a few findings per script.

Figma's agent drew our findings as built-in annotations (fixed dark boxes; colours can't be set)
and slowly, shape by shape (Steve, 2026-12-22). It CAN run code, but one script for 16 findings
was over its length limit for a single run — so the call-outs come as several short scripts,
each under MAX_CHARS. Run them in order: the first clears call-outs from an earlier run; each
adds its boxes below those already drawn, into one group "UI Traps findings".

Style = the report's: trap name in white on its Tenet colour, Montserrat / Open Sans, severity
colours, a box beside each issue with an outline and a leader line. Presentation only.
"""

import json

MAX_CHARS = 8000

# Compact on purpose (the length limit). D = {id, w, h, first, f: [finding, ...]}; a finding is
# {n: number, t: trap, c: tenet colour, e: tenet, s: severity, v: severity colour,
#  k: confidence, h: headline, d: description, r: recommendation, l: [[x, y, w, h], ...]}.
_LOGIC = r"""const fr=await figma.getNodeByIdAsync(D.id);if(!fr||!("width"in fr))throw new Error("UI Traps: frame not found");
const ld=async(f,s,b)=>{try{await figma.loadFontAsync({family:f,style:s});return{family:f,style:s}}catch(e){const g={family:"Inter",style:b};await figma.loadFontAsync(g);return g}};
const H=await ld("Montserrat","SemiBold","Semi Bold"),R=await ld("Open Sans","Regular","Regular"),B=await ld("Open Sans","Bold","Bold");
const P=h=>[{type:"SOLID",color:{r:parseInt(h.substr(1,2),16)/255,g:parseInt(h.substr(3,2),16)/255,b:parseInt(h.substr(5,2),16)/255}}];
const T=(s,f,z,c)=>{const t=figma.createText();t.fontName=f;t.fontSize=z;t.characters=s;t.fills=P(c);return t};
const A=(p,t)=>{p.appendChild(t);t.layoutAlign="STRETCH";t.textAutoResize="HEIGHT";return t};
const pa=fr.parent,NM="UI Traps findings";let g=pa.children.find(n=>n.type==="GROUP"&&n.name===NM);
if(g&&D.first){g.remove();g=null}
const old=g?g.children.filter(n=>n.type==="FRAME"):[],sx=fr.width/D.w,sy=fr.height/D.h,W=320,G=48,X=fr.x,Y=fr.y,FB=Y+fr.height,mk=[];
const XL=X-G-W,XR=X+fr.width+G,sd0=n=>Math.abs(n.x-XL)<1?"L":Math.abs(n.x-XR)<1?"R":"B",nb=k=>Math.max(k==="B"?FB+G:Y,...old.filter(n=>sd0(n)===k).map(n=>n.y+n.height+16));
const ny={L:nb("L"),R:nb("R"),B:nb("B")};
for(const f of D.f){const c=figma.createFrame();c.name="Trap "+f.n+" · "+f.t;c.layoutMode="VERTICAL";c.itemSpacing=8;c.paddingTop=c.paddingBottom=c.paddingLeft=c.paddingRight=16;
c.primaryAxisSizingMode="AUTO";c.counterAxisSizingMode="FIXED";c.resize(W,100);c.fills=P("#FFFFFF");c.strokes=P("#E2E5EA");c.cornerRadius=11;
const tp=figma.createFrame();tp.layoutMode="HORIZONTAL";tp.itemSpacing=8;tp.counterAxisAlignItems="CENTER";tp.primaryAxisSizingMode=tp.counterAxisSizingMode="AUTO";tp.fills=[];
const pl=figma.createFrame();pl.layoutMode="HORIZONTAL";pl.primaryAxisSizingMode=pl.counterAxisSizingMode="AUTO";pl.paddingTop=pl.paddingBottom=5;pl.paddingLeft=pl.paddingRight=11;pl.cornerRadius=6;pl.fills=P(f.c);
pl.appendChild(T(f.t,B,11.5,"#FFFFFF"));tp.appendChild(pl);tp.appendChild(T("Trap "+f.n+(f.e?" · "+f.e:""),R,11,"#8B929C"));c.appendChild(tp);
A(c,T(f.h,H,15,"#1B1E24"));const m=A(c,T("Severity: "+f.s+"  |  Confidence: "+f.k,R,12.5,"#565D68"));m.setRangeFills(10,10+f.s.length,P(f.v));m.setRangeFontName(10,10+f.s.length,B);
if(f.d)A(c,T(f.d,R,13,"#565D68"));if(f.r){const t=A(c,T("Recommendation: "+f.r,R,13,"#565D68"));t.setRangeFontName(0,15,B)}
pa.appendChild(c);mk.push(c);const l=f.l[0];
if(!l){c.x=X;c.y=ny.B;ny.B=c.y+c.height+16;continue}
const ix=X+l[0]*sx,iy=Y+l[1]*sy,iw=l[2]*sx,ih=l[3]*sy,sd=ix+iw/2<X+fr.width/2?"L":"R";
c.x=sd==="L"?XL:XR;c.y=Math.max(iy,ny[sd]);ny[sd]=c.y+c.height+16;
for(const q of f.l){const r=figma.createRectangle();r.name="Issue · Trap "+f.n;r.x=X+q[0]*sx-3;r.y=Y+q[1]*sy-3;r.resize(Math.max(1,q[2]*sx+6),Math.max(1,q[3]*sy+6));r.fills=[];r.strokes=P(f.c);r.strokeWeight=2;r.cornerRadius=4;pa.appendChild(r);mk.push(r)}
const x1=sd==="L"?c.x+W:c.x,y1=c.y+22,x2=sd==="L"?ix-3:ix+iw+3,y2=iy+ih/2,v=figma.createVector(),mx=Math.min(x1,x2),my=Math.min(y1,y2);
v.name="Leader · Trap "+f.n;v.vectorPaths=[{windingRule:"NONE",data:"M "+(x1-mx)+" "+(y1-my)+" L "+(x2-mx)+" "+(y2-my)}];v.x=mx;v.y=my;v.strokes=P(f.c);v.strokeWeight=1.5;pa.appendChild(v);mk.push(v)}
if(g)mk.forEach(n=>g.appendChild(n));else if(mk.length){g=figma.group(mk,pa);g.name=NM}
return "UI Traps: drew "+D.f.length+" call-outs";"""


def _compact(f: dict, sev_colors: dict) -> dict:
    return {"n": f"{int(f.get('trap_number') or 0):02d}", "t": f.get("trap_name", ""),
            "c": f.get("tenet_color", "#4A4744"), "e": f.get("tenet", ""),
            "s": f.get("severity", "Medium"), "v": sev_colors.get(f.get("severity"), "#565D68"),
            "k": f.get("confidence", "Low"), "h": f.get("headline", ""),
            "d": f.get("description", ""), "r": f.get("recommendation", ""),
            "l": [[round(l["x"]), round(l["y"]), round(l["width"]), round(l["height"])]
                  for l in f.get("locations") or []]}


def _script(frame: dict, items: list, first: bool) -> str:
    data = {"id": frame.get("node_id", ""), "w": frame.get("width") or 1, "h": frame.get("height") or 1,
            "first": first, "f": items}
    return "const D=" + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";\n" + _LOGIC


def build_draw_scripts(callouts: dict, max_chars: int = MAX_CHARS) -> list:
    """Scripts to run in order, each under max_chars where possible (a single very long
    finding gets a script of its own). Each runs as the body of an async function."""
    frame = callouts.get("frame") or {}
    sev = ((callouts.get("style") or {}).get("severity_colors")) or {}
    items = [_compact(f, sev) for f in callouts.get("findings") or []]
    scripts, batch = [], []
    for it in items:
        if batch and len(_script(frame, batch + [it], not scripts)) > max_chars:
            scripts.append(_script(frame, batch, not scripts))
            batch = []
        batch.append(it)
    if batch or not scripts:
        scripts.append(_script(frame, batch, not scripts))
    return scripts
