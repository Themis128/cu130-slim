#!/usr/bin/env python3
"""Render Cloudless branded security infographics for newsletter packages."""
import argparse, math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

W,H=1200,1500
NAVY="#0b1220"; PANEL="#111c31"; TEAL="#22d3e6"; TEXT="#e5eefc"; MUTED="#91a4bd"; RED="#fb7185"; AMBER="#fbbf24"; GREEN="#34d399"; PURPLE="#a78bfa"

def font(size,bold=False):
    names=["/usr/share/fonts/truetype/work-sans/WorkSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/work-sans/WorkSans-Regular.ttf",
           "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
    for n in names:
        if Path(n).exists(): return ImageFont.truetype(n,size)
    return ImageFont.load_default()

def wrap(draw,text,f,maxw):
    out=[]
    for part in text.split("\n"):
        words=part.split(); line=""
        for w in words:
            trial=(line+" "+w).strip()
            if draw.textbbox((0,0),trial,font=f)[2] <= maxw or not line: line=trial
            else: out.append(line); line=w
        out.append(line)
    return out

def base(title,subtitle):
    im=Image.new("RGB",(W,H),NAVY); d=ImageDraw.Draw(im)
    d.rectangle((0,0,W,14),fill=TEAL)
    d.text((70,55),"cloudless.gr",font=font(30,True),fill=TEAL)
    d.text((70,112),title,font=font(58,True),fill=TEXT)
    d.text((70,188),subtitle,font=font(27),fill=MUTED)
    d.rounded_rectangle((70,245,1130,305),radius=18,fill="#13233d",outline="#24405f")
    d.text((100,260),"Security gaps become business risk when ownership is unclear",font=font(25,True),fill=TEXT)
    return im,d

def footer(d):
    d.line((70,1390,1130,1390),fill="#26364f",width=2)
    d.text((70,1415),"cloudless.gr",font=font(30,True),fill=TEAL)
    d.text((340,1422),"Security engineering for the Visibility Era",font=font(23),fill=MUTED)

def box(d,xy,title,body,accent):
    x1,y1,x2,y2=xy; d.rounded_rectangle(xy,radius=22,fill=PANEL,outline=accent,width=3)
    d.ellipse((x1+24,y1+24,x1+62,y1+62),fill=accent)
    d.text((x1+82,y1+25),title,font=font(27,True),fill=TEXT)
    yy=y1+76
    for line in wrap(d,body,font(22),x2-x1-70)[:5]:
        d.text((x1+30,yy),line,font=font(22),fill=MUTED); yy+=31

def attack(path):
    im,d=base("The Java exploitation chain","How one exposed weakness becomes company wide access")
    items=[("Internet exposed edge","A forgotten service, admin console, or vulnerable dependency is indexed and scanned.",TEAL),("Initial foothold","Deserialization, expression injection, or a known CVE gives the attacker code execution.",RED),("Credential access","The intruder reads configuration, tokens, keystores, cloud metadata, and cached secrets.",AMBER),("Lateral movement","Valid accounts and trusted internal services turn one host into several systems.",PURPLE),("Business impact","Data theft, ransomware, fraud, outage, and regulatory exposure follow.",GREEN)]
    y=350
    for i,(t,b,c) in enumerate(items):
        box(d,(85,y,1115,y+155),f"{i+1}. {t}",b,c)
        if i<4:
            d.line((600,y+155,600,y+205),fill=TEAL,width=6); d.polygon([(600,y+215),(585,y+195),(615,y+195)],fill=TEAL)
        y+=205
    footer(d); im.save(path/"java-gap-attack-chain.png",quality=95)

def defense(path):
    im,d=base("Close the gap before attackers use it","A practical defense map for legacy Java estates")
    items=[("Know the estate","Inventory applications, owners, Java versions, exposure, dependencies, and serialization use.",TEAL),("Shrink the attack surface","Remove public exposure, segment networks, restrict management planes, and patch exploitable paths first.",RED),("Harden runtime behavior","Use serialization filters, current JVMs, least privilege, secrets managers, and strong identity controls.",AMBER),("Detect the unusual","Centralize logs, alert on child processes, outbound connections, credential access, and new persistence.",PURPLE),("Practice recovery","Test backups, incident ownership, revocation, isolation, and communication before a crisis.",GREEN)]
    positions=[(70,345,585,585),(615,345,1130,585),(70,625,585,865),(615,625,1130,865),(250,905,950,1190)]
    for (t,b,c),xy in zip(items,positions): box(d,xy,t,b,c)
    d.rounded_rectangle((290,1230,910,1335),radius=20,fill="#0f2d35",outline=TEAL,width=3)
    d.text((325,1255),"Priority rule",font=font(27,True),fill=TEAL)
    d.text((325,1295),"Fix exploitable and exposed systems first, then modernize the rest.",font=font(23),fill=TEXT)
    footer(d); im.save(path/"java-gap-defense-map.png",quality=95)

def legacy_map(path):
    im,d=base("Legacy risk in the AI and quantum era","Old languages meet faster attackers and new cryptography deadlines")
    cols=[("Legacy runtime",["Java deserialization","COBOL and assembler","C and C++ memory risk","PHP and Python object injection"],TEAL),("AI acceleration",["Faster vulnerability discovery","Better phishing and social engineering","Automated exploit adaptation","Shorter patch windows"],RED),("Quantum pressure",["Harvest now decrypt later","Long lived data needs PQC","Inventory cryptographic use","Plan migration before deadlines"],PURPLE)]
    x=70
    for title,bullets,color in cols:
        d.rounded_rectangle((x,350,x+330,1120),radius=24,fill=PANEL,outline=color,width=3)
        d.text((x+30,385),title,font=font(29,True),fill=color)
        yy=465
        for b in bullets:
            d.ellipse((x+30,yy+8,x+44,yy+22),fill=color)
            lines=wrap(d,b,font(22),245)
            for line in lines: d.text((x+60,yy),line,font=font(22),fill=TEXT); yy+=30
            yy+=34
        x+=380
    d.rounded_rectangle((130,1185,1070,1325),radius=22,fill="#13233d",outline=TEAL,width=3)
    d.text((170,1212),"Security leadership question",font=font(27,True),fill=TEAL)
    d.text((170,1255),"Which legacy component would hurt most if exploited tomorrow, and who owns it?",font=font(24),fill=TEXT)
    footer(d); im.save(path/"legacy-risk-ai-quantum-map.png",quality=95)

def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--out",required=True); ns=ap.parse_args(); out=Path(ns.out); out.mkdir(parents=True,exist_ok=True)
    attack(out); defense(out); legacy_map(out)
    print("rendered",out)
if __name__=="__main__": main()
