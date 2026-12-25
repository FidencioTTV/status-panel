// HostProtocolTests.cs - unit tests for the host's message allowlist, source checks and geometry.
using System;
using StatusPanelHost;

public static class HostProtocolTests
{
    static int pass = 0, fail = 0;
    static void Check(string name, bool ok)
    {
        if (ok) { pass++; Console.WriteLine("PASS " + name); }
        else { fail++; Console.WriteLine("FAIL " + name); }
    }
    static bool Rejected(string json) { return !Protocol.ParseMessage(json).Ok; }

    public static int Main()
    {
        HostCommand c;
        c = Protocol.ParseMessage("{\"type\":\"theme\",\"theme\":\"dark\"}");
        Check("theme dark accepted", c.Ok && c.Kind == HostCommandKind.Theme && c.Theme == "dark");
        c = Protocol.ParseMessage(" {\"theme\": \"light\", \"type\": \"theme\"} ");
        Check("theme light accepted (key order free, whitespace ok)", c.Ok && c.Theme == "light");
        Check("theme system rejected", Rejected("{\"type\":\"theme\",\"theme\":\"system\"}"));
        Check("theme uppercase rejected", Rejected("{\"type\":\"theme\",\"theme\":\"Dark\"}"));
        Check("theme extra field rejected", Rejected("{\"type\":\"theme\",\"theme\":\"dark\",\"exec\":\"calc\"}"));
        Check("theme missing value rejected", Rejected("{\"type\":\"theme\"}"));
        Check("theme non-string rejected", Rejected("{\"type\":\"theme\",\"theme\":1}"));
        Check("duplicate key rejected", Rejected("{\"type\":\"theme\",\"theme\":\"dark\",\"theme\":\"light\"}"));

        c = Protocol.ParseMessage("{\"type\":\"window\",\"expanded\":true,\"client_width\":380,\"client_height\":980}");
        Check("window expand accepted", c.Ok && c.Kind == HostCommandKind.Window && c.Expanded);
        c = Protocol.ParseMessage("{\"type\":\"window\",\"expanded\":false}");
        Check("window fold accepted", c.Ok && c.Kind == HostCommandKind.Window && !c.Expanded);
        Check("window expanded string rejected", Rejected("{\"type\":\"window\",\"expanded\":\"true\"}"));
        Check("window expanded missing rejected", Rejected("{\"type\":\"window\"}"));
        Check("window extra field rejected", Rejected("{\"type\":\"window\",\"expanded\":true,\"cmd\":\"x\"}"));
        Check("window float size rejected", Rejected("{\"type\":\"window\",\"expanded\":true,\"client_width\":3.5}"));
        Check("window negative size rejected", Rejected("{\"type\":\"window\",\"expanded\":true,\"client_width\":-1}"));
        Check("unknown type rejected", Rejected("{\"type\":\"eval\",\"code\":\"1\"}"));
        Check("review action type rejected", Rejected("{\"type\":\"review-action\",\"action\":\"accept\"}"));
        Check("array rejected", Rejected("[{\"type\":\"theme\"}]"));
        Check("plain string rejected", Rejected("\"theme dark\""));
        Check("trailing data rejected", Rejected("{\"type\":\"theme\",\"theme\":\"dark\"} {}"));
        Check("nested object rejected", Rejected("{\"type\":\"theme\",\"theme\":{\"a\":1}}"));
        Check("null rejected", Rejected(null));
        Check("oversized rejected", Rejected("{\"type\":\"theme\",\"theme\":\"dark\",\"pad\":\"" + new string('a', 600) + "\"}"));
        c = Protocol.ParseMessage("{\"type\":\"theme\",\"theme\":\"\\u0064ark\"}");
        Check("escaped unicode u0064ark decodes to dark and is accepted", c.Ok && c.Theme == "dark");

        Check("source 127.0.0.1 panel trusted", Protocol.IsTrustedSource("http://127.0.0.1:8765/panel.html", 8765));
        Check("source localhost panel trusted", Protocol.IsTrustedSource("http://localhost:8765/panel.html?theme=light", 8765));
        Check("source readonly=1 refused", !Protocol.IsTrustedSource("http://127.0.0.1:8765/panel.html?readonly=1", 8765));
        Check("source readonly=1 among params refused", !Protocol.IsTrustedSource("http://127.0.0.1:8765/panel.html?map=open&readonly=1", 8765));
        Check("source wrong port refused", !Protocol.IsTrustedSource("http://127.0.0.1:9999/panel.html", 8765));
        Check("source other host refused", !Protocol.IsTrustedSource("http://example.com:8765/panel.html", 8765));
        Check("source https refused", !Protocol.IsTrustedSource("https://127.0.0.1:8765/panel.html", 8765));
        Check("source other path refused", !Protocol.IsTrustedSource("http://127.0.0.1:8765/other.html", 8765));
        Check("source null refused", !Protocol.IsTrustedSource(null, 8765));
        Check("nav loopback asset allowed", Protocol.IsAllowedNavigation("http://127.0.0.1:8765/status-data.js", 8765));
        Check("nav external blocked", !Protocol.IsAllowedNavigation("https://example.com/", 8765));
        Check("nav file blocked", !Protocol.IsAllowedNavigation("file:///C:/x.html", 8765));

        WorkArea w = new WorkArea(2560, -427, 4000, 2085);
        RectI folded = new RectI(2560, -427, 380, 980);
        RectI ex = Protocol.ComputeExpand(folded, w, 1120);
        Check("expand 380 -> 1120 keeps left/top", ex.Equals(new RectI(2560, -427, 1120, 980)));
        RectI ex2 = Protocol.ComputeExpand(new RectI(3600, -427, 380, 980), w, 1120);
        Check("expand near right edge shifts left to fit", ex2.Left + ex2.Width <= 4000 && ex2.Width == 1120);
        RectI fo = Protocol.ComputeFold(ex, folded, 380, w);
        Check("fold restores saved folded rect", fo.Equals(folded));

        // Startup placement: clamp against the monitor that contains the start rect, not the primary.
        WorkArea primary = new WorkArea(0, 0, 2560, 1392);
        RectI startDefault = new RectI(2560, -427, 380, 980);
        RectI placedOnTarget = Protocol.ComputeFold(startDefault, startDefault, 380, w);
        Check("startup: clamp against second-monitor work area keeps 2560,-427 380x980", placedOnTarget.Equals(startDefault));
        RectI placedOnPrimary = Protocol.ComputeFold(startDefault, startDefault, 380, primary);
        Check("startup: clamping against primary work area would wrongly move it to 2180 (why WorkForRect is used)", placedOnPrimary.Left == 2180);
        RectI savedSecond = new RectI(3100, -200, 380, 980);
        Check("startup: saved folded rect on second monitor is kept", Protocol.ComputeFold(savedSecond, savedSecond, 380, w).Equals(savedSecond));
        RectI fo2 = Protocol.ComputeFold(new RectI(2560, -427, 1120, 980), null, 380, w);
        Check("fold without saved keeps right edge", fo2.Equals(new RectI(3300, -427, 380, 980)));
        RectI tall = Protocol.ComputeFold(new RectI(2560, 1500, 1120, 980), new RectI(2560, 1500, 380, 980), 380, w);
        Check("fold clamps vertically inside work area", tall.Top + tall.Height <= 2085 && tall.Top >= -427);

        Check("colorref #12151C -> 0x001C1512", Protocol.HexToColorRef("#12151C") == 0x001C1512);
        Check("colorref #FFFFFF -> 0x00FFFFFF", Protocol.HexToColorRef("#FFFFFF") == 0x00FFFFFF);
        Check("colorref #E2E8F0 -> 0x00F0E8E2", Protocol.HexToColorRef("#E2E8F0") == 0x00F0E8E2);
        Check("colorref #1E2430 -> 0x0030241E", Protocol.HexToColorRef("#1E2430") == 0x0030241E);
        Check("colorref #0F1419 -> 0x0019140F", Protocol.HexToColorRef("#0F1419") == 0x0019140F);
        Check("colorref #F1F5F9 -> 0x00F9F5F1", Protocol.HexToColorRef("#F1F5F9") == 0x00F9F5F1);
        Check("panel title exact", Protocol.PanelTitle == "twitch.tv/fidencio \u2014 Status Panel");

        Console.WriteLine("TOTAL " + pass + "/" + (pass + fail));
        return fail == 0 ? 0 : 1;
    }
}
