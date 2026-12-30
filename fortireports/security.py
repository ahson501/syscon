from reportlab.lib import colors
from reportlab.platypus import Paragraph, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet

SECTIONS = [  # title, fields, filter
    ("Failed admin logins", ["srcip", "user"], 'logdesc="Admin login failed"'),
    ("Successful admin logins", ["srcip", "user"], 'logdesc="Admin login successful"'),
    ("Configuration changes", ["user", "cfgpath", "action"], 'type="event" | cfgpath!=""'),
    ("DNS events", ["srcip", "qname", "action"], 'type="utm" | subtype="dns"'),
    ("Application control", ["srcip", "app", "action"], 'type="utm" | subtype="app-ctrl"'),
    ("Threat detections", ["srcip", "attack", "virus", "action"],
     'type="utm" | subtype=~"virus|ips|anomaly"'),
    ("VPN events", ["user", "remip", "action"], 'type="event" | subtype="vpn"'),
    ("Web filtering", ["srcip", "hostname", "action"], 'type="utm" | subtype="webfilter" | hostname!=""'),
    ("Antivirus / malware detections", ["srcip", "virus", "action"], 'type="utm" | subtype="virus" | virus!=""'),
    ("IPS / intrusion prevention attacks", ["srcip", "attack", "action"], 'type="utm" | subtype="ips" | attack!=""'),
    ("Botnet / high-risk outbound", ["srcip", "dstip", "crlevel"], 'type="utm" | subtype=~"ips|webfilter|dns" | crlevel=~"critical|high"'),
    ("Firewall policy hit count", ["policyid", "srcip", "dstip", "action"], 'policyid!=""'),
    ("SSL / certificate & SSH events", ["srcip", "dstip", "action"], 'type="utm" | subtype="ssl" | action!=""'),
    ("DHCP / system events", ["logdesc", "action", "msg"], 'type="event" | subtype=~"system|dhcp" | logdesc!=""'),
]

def security_story(loki, rng):
    styles = getSampleStyleSheet()
    cell = styles["BodyText"]
    cell.fontSize, cell.wordWrap = 8, "CJK"
    story = []
    for title, fields, cond in SECTIONS:
        query = (f'topk(15, sum by ({", ".join(fields)}) '
                 f'(count_over_time({{job="fortigate"}} | logfmt | {cond} [{rng}])))')
        result = sorted(loki("query", query), key=lambda x: -float(x["value"][1]))
        story += [Spacer(1, 8), Paragraph(title, styles["Heading2"])]
        if not result:
            story.append(Paragraph("No events found.", styles["BodyText"]))
            continue
        rows = [fields + ["count"]]
        for x in result:
            values = [x["metric"].get(f, "-") for f in fields]
            values = [v.replace("&", "&amp;").replace("<", "&lt;") for v in values]
            rows.append([Paragraph(v, cell) for v in values] + [f'{float(x["value"][1]):,.0f}'])
        table = Table(rows, colWidths=[440 / len(fields)] * len(fields) + [70], repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#14213d")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
            ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story.append(table)
    return story