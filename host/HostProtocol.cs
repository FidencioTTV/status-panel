// HostProtocol.cs - pure logic for the native Status Panel host (no WinForms / WebView2 types),
// so it can be unit-tested on any platform. Mirrors panel_server.py compute_expand / compute_fold.
using System;
using System.Collections.Generic;
using System.Globalization;
using System.Text;

namespace StatusPanelHost
{
    public struct RectI
    {
        public int Left, Top, Width, Height;
        public RectI(int l, int t, int w, int h) { Left = l; Top = t; Width = w; Height = h; }
        public override string ToString() { return Left + "," + Top + "," + Width + "x" + Height; }
        public override bool Equals(object o) { if (!(o is RectI)) return false; RectI r = (RectI)o; return r.Left == Left && r.Top == Top && r.Width == Width && r.Height == Height; }
        public override int GetHashCode() { return Left ^ Top ^ Width ^ Height; }
    }

    public struct WorkArea
    {
        public int Left, Top, Right, Bottom;
        public WorkArea(int l, int t, int r, int b) { Left = l; Top = t; Right = r; Bottom = b; }
    }

    public enum HostCommandKind { None, Theme, Window }

    public sealed class HostCommand
    {
        public HostCommandKind Kind;
        public string Theme;      // "light" | "dark"
        public bool Expanded;
        public string Error;
        public bool Ok { get { return Kind != HostCommandKind.None; } }
    }

    public static class Protocol
    {
        public const string PanelTitle = "twitch.tv/fidencio \u2014 Status Panel";
        public const int FoldedWidth = 380;
        public const int FoldedHeight = 980;
        public const int ExpandedWidth = 1120;
        public const int NarrowThreshold = 700;
        public const int MaxMessageChars = 512;

        // Only the loopback panel page may talk to the host.
        public static bool IsTrustedSource(string source, int port)
        {
            if (string.IsNullOrEmpty(source)) return false;
            Uri u;
            if (!Uri.TryCreate(source, UriKind.Absolute, out u)) return false;
            if (u.Scheme != "http") return false;
            if (!(u.Host == "127.0.0.1" || u.Host.Equals("localhost", StringComparison.OrdinalIgnoreCase))) return false;
            if (u.Port != port) return false;
            if (!string.Equals(u.AbsolutePath, "/panel.html", StringComparison.Ordinal)) return false;
            // OBS / stream view is read-only: never accept commands from it.
            string q = u.Query ?? "";
            foreach (string part in q.TrimStart('?').Split('&'))
            {
                string[] kv = part.Split(new char[] { '=' }, 2);
                if (kv[0].Equals("readonly", StringComparison.OrdinalIgnoreCase) && kv.Length == 2 && kv[1] == "1") return false;
            }
            return true;
        }

        public static bool IsAllowedNavigation(string uri, int port)
        {
            if (string.IsNullOrEmpty(uri)) return false;
            if (uri == "about:blank") return true;
            Uri u;
            if (!Uri.TryCreate(uri, UriKind.Absolute, out u)) return false;
            if (u.Scheme != "http") return false;
            if (!(u.Host == "127.0.0.1" || u.Host.Equals("localhost", StringComparison.OrdinalIgnoreCase))) return false;
            return u.Port == port;
        }

        // Strict allowlist. Accepts exactly:
        //   {"type":"theme","theme":"light"|"dark"}
        //   {"type":"window","expanded":true|false[,"client_width":int][,"client_height":int]}
        // Anything else (extra keys, strings instead of JSON objects, "system", scripts) is rejected.
        public static HostCommand ParseMessage(string json)
        {
            HostCommand c = new HostCommand();
            c.Kind = HostCommandKind.None;
            if (json == null) { c.Error = "empty"; return c; }
            if (json.Length > MaxMessageChars) { c.Error = "too large"; return c; }
            Dictionary<string, object> obj;
            try { obj = MiniJson.ParseObject(json); }
            catch (FormatException e) { c.Error = "invalid JSON: " + e.Message; return c; }
            object t;
            if (!obj.TryGetValue("type", out t) || !(t is string)) { c.Error = "type is required"; return c; }
            string type = (string)t;
            if (type == "theme")
            {
                if (obj.Count != 2) { c.Error = "unexpected field(s)"; return c; }
                object th;
                if (!obj.TryGetValue("theme", out th) || !(th is string)) { c.Error = "theme is required"; return c; }
                if ((string)th != "light" && (string)th != "dark") { c.Error = "theme must be light or dark"; return c; }
                c.Kind = HostCommandKind.Theme; c.Theme = (string)th; return c;
            }
            if (type == "window")
            {
                object ex;
                if (!obj.TryGetValue("expanded", out ex) || !(ex is bool)) { c.Error = "expanded must be true or false"; return c; }
                foreach (KeyValuePair<string, object> kv in obj)
                {
                    if (kv.Key == "type" || kv.Key == "expanded") continue;
                    if (kv.Key == "client_width" || kv.Key == "client_height")
                    {
                        if (!(kv.Value is long)) { c.Error = kv.Key + " must be an integer"; return c; }
                        long v = (long)kv.Value;
                        if (v < 0 || v > 100000) { c.Error = kv.Key + " out of range"; return c; }
                        continue;
                    }
                    c.Error = "unexpected field(s)"; return c;
                }
                c.Kind = HostCommandKind.Window; c.Expanded = (bool)ex; return c;
            }
            c.Error = "unknown type";
            return c;
        }

        static int ClampVertical(int top, int height, WorkArea w)
        {
            if (height > w.Bottom - w.Top) return w.Top;
            if (top + height > w.Bottom) top = w.Bottom - height;
            if (top < w.Top) top = w.Top;
            return top;
        }

        public static RectI ComputeExpand(RectI rect, WorkArea w, int expandedWidth)
        {
            int targetW = Math.Max(1, Math.Min(expandedWidth, w.Right - w.Left));
            int targetX = Math.Min(rect.Left, w.Right - targetW);
            targetX = Math.Max(targetX, w.Left);
            return new RectI(targetX, ClampVertical(rect.Top, rect.Height, w), targetW, rect.Height);
        }

        public static RectI ComputeFold(RectI current, RectI? saved, int foldedWidth, WorkArea w)
        {
            int left, top, width, height;
            if (saved.HasValue) { left = saved.Value.Left; top = saved.Value.Top; width = saved.Value.Width; height = saved.Value.Height; }
            else
            {
                left = current.Left; top = current.Top; width = current.Width; height = current.Height;
                int right = left + width;
                width = Math.Min(foldedWidth, w.Right - w.Left);
                left = right - width;
            }
            width = Math.Max(1, Math.Min(width, w.Right - w.Left));
            if (left + width > w.Right) left = w.Right - width;
            left = Math.Max(left, w.Left);
            return new RectI(left, ClampVertical(top, height, w), width, height);
        }

        // Windows COLORREF is 0x00BBGGRR.
        public static int HexToColorRef(string hex)
        {
            string s = (hex ?? "").Trim();
            if (s.StartsWith("#")) s = s.Substring(1);
            if (s.Length != 6) throw new ArgumentException("expected #RRGGBB");
            int r = int.Parse(s.Substring(0, 2), NumberStyles.HexNumber, CultureInfo.InvariantCulture);
            int g = int.Parse(s.Substring(2, 2), NumberStyles.HexNumber, CultureInfo.InvariantCulture);
            int b = int.Parse(s.Substring(4, 2), NumberStyles.HexNumber, CultureInfo.InvariantCulture);
            return (b << 16) | (g << 8) | r;
        }
    }

    // Minimal strict JSON reader: one object, string keys, string / bool / null / integer values only.
    // Duplicate keys, nested objects/arrays, floats, trailing data are rejected.
    internal static class MiniJson
    {
        public static Dictionary<string, object> ParseObject(string s)
        {
            int i = 0;
            SkipWs(s, ref i);
            if (i >= s.Length || s[i] != '{') throw new FormatException("expected object");
            i++;
            Dictionary<string, object> d = new Dictionary<string, object>(StringComparer.Ordinal);
            SkipWs(s, ref i);
            if (i < s.Length && s[i] == '}') { i++; }
            else
            {
                while (true)
                {
                    SkipWs(s, ref i);
                    string k = ParseString(s, ref i);
                    SkipWs(s, ref i);
                    if (i >= s.Length || s[i] != ':') throw new FormatException("expected :");
                    i++;
                    SkipWs(s, ref i);
                    object v = ParseValue(s, ref i);
                    if (d.ContainsKey(k)) throw new FormatException("duplicate key");
                    d[k] = v;
                    SkipWs(s, ref i);
                    if (i < s.Length && s[i] == ',') { i++; continue; }
                    if (i < s.Length && s[i] == '}') { i++; break; }
                    throw new FormatException("expected , or }");
                }
            }
            SkipWs(s, ref i);
            if (i != s.Length) throw new FormatException("trailing data");
            return d;
        }

        static void SkipWs(string s, ref int i) { while (i < s.Length && (s[i] == ' ' || s[i] == '\t' || s[i] == '\n' || s[i] == '\r')) i++; }

        static object ParseValue(string s, ref int i)
        {
            if (i >= s.Length) throw new FormatException("unexpected end");
            char c = s[i];
            if (c == '"') return ParseString(s, ref i);
            if (c == 't' && Match(s, i, "true")) { i += 4; return true; }
            if (c == 'f' && Match(s, i, "false")) { i += 5; return false; }
            if (c == 'n' && Match(s, i, "null")) { i += 4; return null; }
            if (c == '-' || (c >= '0' && c <= '9'))
            {
                int start = i;
                if (s[i] == '-') i++;
                int digits = 0;
                while (i < s.Length && s[i] >= '0' && s[i] <= '9') { i++; digits++; }
                if (digits == 0) throw new FormatException("bad number");
                if (i < s.Length && (s[i] == '.' || s[i] == 'e' || s[i] == 'E')) throw new FormatException("integer expected");
                long v;
                if (!long.TryParse(s.Substring(start, i - start), NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out v)) throw new FormatException("bad number");
                return v;
            }
            throw new FormatException("unsupported value");
        }

        static bool Match(string s, int i, string lit) { return i + lit.Length <= s.Length && string.CompareOrdinal(s, i, lit, 0, lit.Length) == 0; }

        static string ParseString(string s, ref int i)
        {
            if (i >= s.Length || s[i] != '"') throw new FormatException("expected string");
            i++;
            StringBuilder sb = new StringBuilder();
            while (true)
            {
                if (i >= s.Length) throw new FormatException("unterminated string");
                char c = s[i++];
                if (c == '"') return sb.ToString();
                if (c == '\\')
                {
                    if (i >= s.Length) throw new FormatException("bad escape");
                    char e = s[i++];
                    switch (e)
                    {
                        case '"': sb.Append('"'); break;
                        case '\\': sb.Append('\\'); break;
                        case '/': sb.Append('/'); break;
                        case 'b': sb.Append('\b'); break;
                        case 'f': sb.Append('\f'); break;
                        case 'n': sb.Append('\n'); break;
                        case 'r': sb.Append('\r'); break;
                        case 't': sb.Append('\t'); break;
                        case 'u':
                            if (i + 4 > s.Length) throw new FormatException("bad escape");
                            sb.Append((char)int.Parse(s.Substring(i, 4), NumberStyles.HexNumber, CultureInfo.InvariantCulture));
                            i += 4; break;
                        default: throw new FormatException("bad escape");
                    }
                    continue;
                }
                if (c < 0x20) throw new FormatException("control char in string");
                sb.Append(c);
            }
        }
    }
}
