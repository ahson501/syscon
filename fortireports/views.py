import csv, io, json, os
from urllib.parse import urlencode
from urllib.request import urlopen
from .security import security_story

from django.shortcuts import render
from django.urls import reverse

from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import Http404, HttpResponse
from django.utils import timezone
from matplotlib.figure import Figure
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import (Image, KeepTogether, Paragraph, SimpleDocTemplate,
                                Spacer, Table, TableStyle)

LOKI_URL = os.environ.get("LOKI_URL", "http://loki:3100")
J = '{job="fortigate"}'
T = J + ' | logfmt | type="traffic"'
RANGES = ("24h", "7d")
NAVY, BLUE, RED = "#14213d", "#2f6fdd", "#d64550"


def count(label, extra="", base=T):
    return f"topk(50, sum by ({label}) (count_over_time({base} {extra} [RANGE])))"


def total(field, by="by (srcip) "):
    return f'sum {by}(sum_over_time({T} | unwrap {field} | __error__="" [RANGE]))'


REPORTS = {  # key: (title, label, query, description)
    # --- Traffic & Network ---
    "top_bandwidth": (
        "Top sources by bandwidth (MB)", "srcip",
        f"topk(10, {total('sentbyte')} + {total('rcvdbyte')})",
        "Sent plus received. Approximate, as long sessions can be counted more than once.",
    ),
    "top_countries": (
        "Top destination countries", "dstcountry",
        count("dstcountry", '| dstcountry!="" | dstcountry!="Reserved"'),
        "Traffic log lines per country.",
    ),
    "top_services": (
        "Top services", "service",
        count("service"),
        "Traffic log lines per service.",
    ),
    "top_denied": (
        "Top denied sources", "srcip",
        count("srcip", '| action="deny"'),
        "fe80 addresses are local IPv6 addresses.",
    ),
    "top_destinations": (
        "Top accepted destinations", "dstip",
        count("dstip", '| subtype="forward" | action="accept" | dstcountry!="Reserved"'),
        "Forwarded traffic that was accepted.",
    ),
    "sdwan": (
        "SD-WAN rules", "vwlname",
        count("vwlname", '| vwlname!=""'),
        "Traffic distribution across SD-WAN rules.",
    ),
    "event_actions": (
        "Event actions", "action",
        count("action", '| type="event" | action!=""', J + " | logfmt"),
        "System, login, and update event actions.",
    ),
    # --- Additional Security, UTM & Infrastructure Reports ---
    "web_filtering": (
        "Web filtering", "hostname",
        count("hostname", '| type="utm" | subtype="webfilter" | hostname!=""', J + " | logfmt"),
        "Top accessed or blocked domains from Web Filter logs.",
    ),
    "antivirus_malware": (
        "Antivirus / malware detections", "virus",
        count("virus", '| type="utm" | subtype="virus" | virus!=""', J + " | logfmt"),
        "Detected malware and virus signatures from Antivirus logs.",
    ),
    "ips_attacks": (
        "IPS / intrusion prevention attacks", "attack",
        count("attack", '| type="utm" | subtype="ips" | attack!=""', J + " | logfmt"),
        "Triggered Intrusion Prevention System (IPS) attack signatures.",
    ),
    "botnet_outbound": (
        "Botnet / high-risk outbound", "dstip",
        count("dstip", '| type="utm" | subtype=~"ips|webfilter|dns" | crlevel=~"critical|high"', J + " | logfmt"),
        "Destination IPs associated with critical or high-risk outbound UTM events.",
    ),
    "policy_hit_count": (
        "Firewall policy hit count", "policyid",
        count("policyid", '| policyid!=""'),
        "Traffic log lines matched per firewall policy ID.",
    ),
    "ssl_ssh_events": (
        "SSL / certificate & SSH events", "action",
        count("action", '| type="utm" | subtype="ssl" | action!=""', J + " | logfmt"),
        "SSL inspection, certificate, and SSH actions from UTM logs.",
    ),
    "dhcp_system_events": (
        "DHCP / system events", "logdesc",
        count("logdesc", '| type="event" | subtype=~"system|dhcp" | logdesc!=""', J + " | logfmt"),
        "DHCP lease activity and core system events by description.",
    ),
    # --- Security, Auth & UTM Events ---
    "admin_login_fail": (
        "Failed admin logins", "srcip",
        count("srcip", '| logdesc="Admin login failed"', J + " | logfmt"),
        "Source IPs with failed administrator login attempts.",
    ),
    "admin_login_ok": (
        "Successful admin logins", "user",
        count("user", '| logdesc="Admin login successful"', J + " | logfmt"),
        "Successful administrator login sessions by user.",
    ),
    "config_changes": (
        "Configuration changes", "cfgpath",
        count("cfgpath", '| type="event" | cfgpath!=""', J + " | logfmt"),
        "Firewall configuration edits by config path.",
    ),
    "dns_events": (
        "DNS events", "qname",
        count("qname", '| type="utm" | subtype="dns"', J + " | logfmt"),
        "Top DNS queried domains from UTM logs.",
    ),
    "app_control": (
        "Application control", "app",
        count("app", '| type="utm" | subtype="app-ctrl"', J + " | logfmt"),
        "Top detected applications from app-control logs.",
    ),
    "threat_detections": (
        "Threat detections", "srcip",
        count("srcip", '| type="utm" | subtype=~"virus|ips|anomaly"', J + " | logfmt"),
        "Source IPs triggering virus, IPS, or anomaly detections.",
    ),
    "vpn_events": (
        "VPN events", "user",
        count("user", '| type="event" | subtype="vpn"', J + " | logfmt"),
        "SSL-VPN and IPsec tunnel events by user.",
    ),
}


def loki(path, query, **params):
    LOKI = os.environ.get("LOKI_URL", "http://loki:3100").rstrip("/") + "/loki/api/v1/"
    url = f"{LOKI}{path.lstrip('/')}?{urlencode({'query': query, **params})}"
    with urlopen(url, timeout=120) as r:
        return json.load(r)["data"]["result"]


def fetch(key, rng):
    _, label, query, _ = REPORTS[key]
    result = loki("query", query.replace("RANGE", rng))
    rows = [(x["metric"].get(label, "?"), float(x["value"][1])) for x in result]
    return sorted(rows, key=lambda row: -row[1])


def picture(fig, max_w=480, max_h=680):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=160)
    w, h = fig.get_size_inches()
    buf.seek(0)
    scale = min(max_w / w, max_h / h)
    return Image(buf, width=w * scale, height=h * scale)


def new_axes(height):
    fig = Figure(figsize=(9, height), layout="constrained")
    ax = fig.subplots()
    ax.spines[["top", "right"]].set_visible(False)
    return fig, ax


def bar_chart(rows, color, fmt):
    fig, ax = new_axes(max(1.4, 0.27 * len(rows) + 0.5))
    rows = rows[::-1]
    bars = ax.barh([r[0][:35] for r in rows], [r[1] for r in rows], color=color)
    ax.bar_label(bars, fmt=fmt, padding=3)
    ax.margins(x=0.1)
    return picture(fig)


def hourly_chart(rng, actions):
    step = 3600 if rng == "24h" else 21600
    query = f"sum by (action) (count_over_time({T} [{step}s]))"
    result = loki("query_range", query, since=rng, step=step)
    series = {x["metric"].get("action", "?"): {int(float(t)): float(v) for t, v in x["values"]}
              for x in result}
    times = sorted({t for s in series.values() for t in s})
    fig, ax = new_axes(3.1)
    bottom = [0] * len(times)
    palette = [BLUE, "#54a24b", "#f2a93b", "#8e6cc0", "#72b7b2"]
    for i, name in enumerate(actions[:5]):
        values = [series.get(name, {}).get(t, 0) for t in times]
        ax.bar(range(len(times)), values, bottom=bottom, label=name,
               color=RED if name == "deny" else palette[i])
        bottom = [a + b for a, b in zip(bottom, values)]
    tz = timezone.get_fixed_timezone(300)  # PKT
    fmt = "%H:%M" if rng == "24h" else "%d %b"
    every = max(1, len(times) // 8)
    ax.set_xticks(range(0, len(times), every),
                  [timezone.datetime.fromtimestamp(t, tz).strftime(fmt) for t in times[::every]])
    if times:
        ax.legend(frameon=False, ncols=5, loc="upper center", bbox_to_anchor=(0.5, 1.15))
    return picture(fig)


def build_pdf(rng):
    styles = getSampleStyleSheet()
    body, head = styles["BodyText"], styles["Heading2"]
    head.textColor = colors.HexColor(NAVY)
    data = {key: fetch(key, rng) for key in REPORTS}
    result = loki("query", f"sum by (action) (count_over_time({T} [{rng}]))")
    actions = dict(sorted(((x["metric"].get("action", "?"), float(x["value"][1])) for x in result),
                          key=lambda a: -a[1]))
    volume = 0
    for field in ("sentbyte", "rcvdbyte"):
        res = loki("query", total(field, "").replace("RANGE", rng))
        volume += float(res[0]["value"][1]) if res else 0
    lines = sum(actions.values())
    bandwidth = [(n, v / 1048576) for n, v in data["top_bandwidth"]]
    data["top_bandwidth"] = bandwidth
    top_mb = bandwidth[0][1] if bandwidth else 0

    def card(value, label):
        return [Paragraph(f'<font size=17 color="white"><b>{value}</b></font>', styles["Title"]),
                Paragraph(f'<para align=center><font color="white">{label}</font></para>', body)]

    cards = Table([[card(f"{volume / 1073741824:,.2f} GB", "data transferred"),
                    card(f"{lines:,.0f}", "traffic log lines"),
                    card(f"{100 * actions.get('deny', 0) / lines if lines else 0:.0f}%", "denied"),
                    card(f"{top_mb:,.0f} MB", "top user")]], colWidths=[127] * 4)
    cards.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(NAVY)),
                               ("LINEAFTER", (0, 0), (2, 0), 3, colors.white),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 12)]))
    story = [Paragraph("FortiGate Network Security Report", styles["Title"]),
             Paragraph(f"<para align=center>Last {rng} | generated "
                       f"{timezone.localtime():%d %b %Y %H:%M}</para>", body),
             Spacer(1, 14), cards, Spacer(1, 14), Paragraph("Executive summary", head)]
    if bandwidth and volume:
        share = 100 * top_mb * 1048576 / volume
        story.append(Paragraph(f"• <b>{bandwidth[0][0]}</b> was the heaviest user, with about "
                               f"{share:.0f}% of all data.", body))
    if data["top_denied"]:
        name, n = data["top_denied"][0]
        story.append(Paragraph(f"• <b>{name}</b> had the most denied traffic ({n:,.0f} entries). "
                               "Worth checking what it is trying to reach.", body))
    story += [Spacer(1, 10), KeepTogether([Paragraph("Traffic actions over time", head),
              hourly_chart(rng, list(actions))])]
    for key in list(REPORTS)[:5]:
        title, _, _, about = REPORTS[key]
        story.append(KeepTogether([
            Paragraph(title, head), Paragraph(about, body),
            bar_chart(data[key], RED if key == "top_denied" else BLUE,
                      "%.1f" if key == "top_bandwidth" else "%d")
            if data[key] else Paragraph("No data.", body)]))

    rows = [["Item", "Name", "Count"]]
    rows += [["SD-WAN rule", n, f"{v:,.0f}"] for n, v in data["sdwan"]]
    rows += [["Event action", n, f"{v:,.0f}"] for n, v in data["event_actions"]]
    table = Table(rows, colWidths=[130, 280, 100], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(NAVY)),
                               ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                               ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey)]))
    story.append(KeepTogether([Paragraph("SD-WAN and events", head), table]))

    story += security_story(loki, rng)

    def fit_images(flowables, max_w=480, max_h=680):
        for item in flowables:
            if isinstance(item, Image):
                scale = min(max_w / item.drawWidth, max_h / item.drawHeight, 1.0)
                item.drawWidth *= scale
                item.drawHeight *= scale
            elif isinstance(item, KeepTogether):
                fit_images(item._content, max_w, max_h)

    fit_images(story)

    def footer(canvas, doc):
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.grey)
        canvas.drawString(40, 22, "Confidential: contains internal IP addresses")
        canvas.drawRightString(555, 22, f"Page {doc.page}")

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=40, rightMargin=40, topMargin=36,
                      bottomMargin=40).build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


REPORT_META = {
    "top_bandwidth": ("📶", "Bandwidth", "Top sources consuming data (sent + received)"),
    "top_countries": ("🌍", "GeoIP", "Destination countries ranked by log volume"),
    "top_services": ("⚙️", "Services", "Most active network protocols and ports"),
    "top_denied": ("🛡️", "Threats", "Sources with the highest denied traffic"),
    "top_destinations": ("🎯", "Destinations", "Most frequently accepted forward targets"),
    "sdwan": ("🔀", "SD-WAN", "Traffic distribution across SD-WAN rules"),
    "event_actions": ("📋", "Events", "System, login, and update event actions"),
    "admin_login_fail": ("⛔", "Auth Alert", "Failed administrator login attempts"),
    "admin_login_ok": ("✅", "Auth", "Successful administrator login sessions"),
    "config_changes": ("🛠️", "Config", "Firewall configuration edits and revisions"),
    "dns_events": ("🌐", "DNS", "DNS query activity and blocked domains"),
    "app_control": ("🧩", "App Control", "Application usage and blocked app events"),
    "threat_detections": ("🚨", "IPS / AV", "Malware, IPS, and anomaly detections"),
    "vpn_events": ("🔒", "VPN", "SSL-VPN and IPsec tunnel connection events"),
}

ALERT_KEYS = {"top_denied", "admin_login_fail", "threat_detections"}


def can_view_fortireports(user):
    return user.is_superuser or user.groups.filter(name='netsec_viewer').exists()


@login_required(login_url='sysportal:sysportal_login')
@user_passes_test(can_view_fortireports, login_url='sysportal:profile')
def index(request):
    sections = []
    for rng in RANGES:
        items = []
        for key, (title, label, _query, about) in REPORTS.items():
            icon, tag, fallback_desc = REPORT_META.get(key, ("📊", "Report", ""))
            items.append({
                "key": key,
                "title": title,
                "label": label,
                "desc": about or fallback_desc,
                "icon": icon,
                "tag": tag,
                "is_alert": key in ALERT_KEYS,
                "csv_url": f"{key}.csv?range={rng}",
            })
        sections.append({
            "range": rng,
            "label": "Last 24 Hours" if rng == "24h" else "Last 7 Days",
            "pdf_url": f"all.pdf?range={rng}",
            "items": items,
        })

    return render(request, "fortireports/index.html", {
        "sections": sections,
        "logout_url": reverse("sysportal:sysportal_logout"),
        "generated_at": timezone.localtime().strftime("%d %b %Y, %H:%M PKT"),
    })


@login_required(login_url='sysportal:sysportal_login')
@user_passes_test(can_view_fortireports, login_url='sysportal:profile')
def download_csv(request, key):
    rng = request.GET.get("range", "24h")
    if key not in REPORTS or rng not in RANGES:
        raise Http404
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{key}_{rng}.csv"'
    writer = csv.writer(response)
    writer.writerow([REPORTS[key][1], "bytes" if key == "top_bandwidth" else "count"])
    writer.writerows((name, int(value)) for name, value in fetch(key, rng))
    return response


@login_required(login_url='sysportal:sysportal_login')
@user_passes_test(can_view_fortireports, login_url='sysportal:profile')
def download_pdf(request):
    rng = request.GET.get("range", "24h")
    if rng not in RANGES:
        raise Http404
    response = HttpResponse(build_pdf(rng), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="fortigate_{rng}.pdf"'
    return response