// Home Cloud desktop app - tray icons (same states, colours and progress ring as the v1 agent, H3/H11) and the
// tray view (icon key + tooltip) computed exactly like the agent's Get-HcTrayView.
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Globalization;
using System.Text.RegularExpressions;

namespace HomeCloud
{
    public sealed class TrayView
    {
        public string Icon;      // idle | syncing | error | needs_you | paused | starting | up:<0..100 step 5> | down:<..>
        public string Tooltip;   // <= 63 characters (Windows limit)
    }

    public static class TrayArt
    {
        public static readonly string[] States = { "idle", "syncing", "error", "needs_you", "paused", "starting" };
        public const string RingColor = "#1A73E8";
        static readonly Regex RingRx = new Regex(@"^(up|down):(\d{1,3})$");

        public static Color StateColor(string state)
        {
            switch (state)
            {
                case "idle": return ColorTranslator.FromHtml("#2E9E44");
                case "syncing": return ColorTranslator.FromHtml("#1A73E8");
                case "error": return ColorTranslator.FromHtml("#D93025");
                case "needs_you": return ColorTranslator.FromHtml("#F29900");
                default: return ColorTranslator.FromHtml("#80868B");
            }
        }

        public static bool IsValidIconKey(string key)
        {
            if (string.IsNullOrEmpty(key)) return false;
            if (Array.IndexOf(States, key) >= 0) return true;
            Match m = RingRx.Match(key);
            if (!m.Success) return false;
            int p = int.Parse(m.Groups[2].Value, CultureInfo.InvariantCulture);
            return p >= 0 && p <= 100 && p % 5 == 0;
        }

        /// <summary>A circle in the state colour with a white glyph (port of New-HcStateBitmap).</summary>
        public static Bitmap StateBitmap(string state, int size)
        {
            Bitmap bmp = new Bitmap(size, size, PixelFormat.Format32bppArgb);
            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.SmoothingMode = SmoothingMode.AntiAlias;
                g.Clear(Color.Transparent);
                using (SolidBrush b = new SolidBrush(StateColor(state))) g.FillEllipse(b, 0f, 0f, size - 1f, size - 1f);
                float s = size / 16f;
                using (Pen pen = new Pen(Color.White, Math.Max(1.5f, 2f * s)))
                using (SolidBrush white = new SolidBrush(Color.White))
                {
                    pen.StartCap = LineCap.Round; pen.EndCap = LineCap.Round; pen.LineJoin = LineJoin.Round;
                    switch (state)
                    {
                        case "idle":
                            g.DrawLines(pen, new PointF[] { new PointF(4.2f * s, 8.3f * s), new PointF(6.8f * s, 10.9f * s), new PointF(11.6f * s, 5.4f * s) });
                            break;
                        case "syncing":
                            {
                                float cx = 7.5f * s, cy = 7.5f * s, r = 3.6f * s, start = 300f, sweep = 260f;
                                g.DrawArc(pen, cx - r, cy - r, 2 * r, 2 * r, start, sweep);
                                double end = (start + sweep) * Math.PI / 180.0;
                                float ex = cx + r * (float)Math.Cos(end), ey = cy + r * (float)Math.Sin(end);
                                float tx = -(float)Math.Sin(end), ty = (float)Math.Cos(end);
                                float nx = (float)Math.Cos(end), ny = (float)Math.Sin(end), a = 2.8f * s;
                                g.FillPolygon(white, new PointF[] {
                                    new PointF(ex + tx * a, ey + ty * a),
                                    new PointF(ex + nx * a * 0.8f, ey + ny * a * 0.8f),
                                    new PointF(ex - nx * a * 0.8f, ey - ny * a * 0.8f) });
                            }
                            break;
                        case "error":
                            g.DrawLine(pen, 5 * s, 5 * s, 10 * s, 10 * s);
                            g.DrawLine(pen, 10 * s, 5 * s, 5 * s, 10 * s);
                            break;
                        case "needs_you":
                            g.DrawLine(pen, 7.5f * s, 3.6f * s, 7.5f * s, 8.6f * s);
                            g.FillEllipse(white, 6.4f * s, 10.2f * s, 2.2f * s, 2.2f * s);
                            break;
                        case "paused":
                            g.DrawLine(pen, 5.8f * s, 4.8f * s, 5.8f * s, 10.2f * s);
                            g.DrawLine(pen, 9.2f * s, 4.8f * s, 9.2f * s, 10.2f * s);
                            break;
                        default:
                            foreach (float x in new float[] { 2.9f, 6.2f, 9.5f })
                                g.FillEllipse(white, x * s, 6.2f * s, 2.6f * s, 2.6f * s);
                            break;
                    }
                }
            }
            return bmp;
        }

        /// <summary>H11 ring: faint blue track, solid arc clockwise from 12 o'clock with pct, arrow up/down
        /// (port of New-HcRingBitmap).</summary>
        public static Bitmap RingBitmap(double pct, string direction, int size)
        {
            if (pct < 0) pct = 0;
            if (pct > 100) pct = 100;
            Color blue = ColorTranslator.FromHtml(RingColor);
            Bitmap bmp = new Bitmap(size, size, PixelFormat.Format32bppArgb);
            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.SmoothingMode = SmoothingMode.AntiAlias;
                g.Clear(Color.Transparent);
                float s = size / 16f, c = 8f * s, r = 6.25f * s;
                RectangleF box = new RectangleF(c - r, c - r, 2 * r, 2 * r);
                using (Pen track = new Pen(Color.FromArgb(80, blue.R, blue.G, blue.B), 3f * s)) g.DrawEllipse(track, box);
                using (Pen pen = new Pen(blue, 3f * s))
                {
                    pen.StartCap = LineCap.Flat; pen.EndCap = LineCap.Flat;
                    if (pct >= 100) g.DrawEllipse(pen, box);
                    else if (pct > 0) g.DrawArc(pen, box, -90f, (float)(3.6 * pct));
                }
                float[] ys = { 4.2f, 7.4f, 7.0f, 11.6f };
                if (direction == "down") ys = new float[] { 16 - 4.2f, 16 - 7.4f, 16 - 7.0f, 16 - 11.6f };
                using (SolidBrush b = new SolidBrush(blue))
                {
                    g.FillPolygon(b, new PointF[] { new PointF(8f * s, ys[0] * s), new PointF(10.9f * s, ys[1] * s), new PointF(5.1f * s, ys[1] * s) });
                    float top = Math.Min(ys[2], ys[3]), h = Math.Abs(ys[3] - ys[2]);
                    g.FillRectangle(b, 7.1f * s, top * s, 1.8f * s, h * s);
                }
            }
            return bmp;
        }

        public static Bitmap ForKey(string key, int size)
        {
            Match m = RingRx.Match(key ?? "");
            if (m.Success) return RingBitmap(int.Parse(m.Groups[2].Value, CultureInfo.InvariantCulture), m.Groups[1].Value, size);
            return StateBitmap(Array.IndexOf(States, key) >= 0 ? key : "starting", size);
        }

        // ---- text helpers (same wording as the agent) ----
        public static string FormatBytes(double bytes)
        {
            CultureInfo inv = CultureInfo.InvariantCulture;
            if (bytes < 1024) return string.Format(inv, "{0} B", (long)Math.Max(0, bytes));
            string[] units = { "KB", "MB", "GB", "TB" };
            double v = bytes;
            int i = -1;
            do { v = v / 1024.0; i++; } while (v >= 1024 && i < units.Length - 1);
            if (v >= 10) return string.Format(inv, "{0:0} {1}", Math.Floor(v + 0.5), units[i]);
            return string.Format(inv, "{0:0.#} {1}", v, units[i]);
        }

        public static string FormatCount(long n, string one, string many)
        {
            if (n == 1) return "1 " + one;
            return n.ToString(CultureInfo.InvariantCulture) + " " + many;
        }

        public static string FormatEta(double? seconds)
        {
            if (!seconds.HasValue) return "";
            long s = (long)seconds.Value;
            if (s < 1) s = 1;
            if (s < 60) return "~" + s + " s";
            if (s < 3600)
            {
                long m = (long)Math.Round(s / 60.0, MidpointRounding.AwayFromZero);
                return m < 60 ? "~" + m + " min" : "~1 h";
            }
            if (s < 86400)
            {
                long h = (long)Math.Floor(s / 3600.0);
                long m = (long)Math.Round((s - h * 3600) / 60.0, MidpointRounding.AwayFromZero);
                if (m >= 60) { h++; m = 0; }
                if (h >= 24) return "~1 d";
                return m == 0 ? "~" + h + " h" : "~" + h + " h " + m + " min";
            }
            long d = (long)Math.Floor(s / 86400.0);
            long hh = (long)Math.Round((s - d * 86400) / 3600.0, MidpointRounding.AwayFromZero);
            if (hh >= 24) { d++; hh = 0; }
            return hh == 0 ? "~" + d + " d" : "~" + d + " d " + hh + " h";
        }

        public static string Tooltip(string detail)
        {
            string t = "Home Cloud: " + Regex.Replace(detail ?? "", @"[\r\n]+", " ").Trim();
            if (t.Length > 63) t = t.Substring(0, 60).TrimEnd() + "...";
            return t;
        }

        static bool Pending(Dictionary<string, object> p, string flag, string items, string bytes)
        {
            object f = Json.Get(p, flag);
            if (f is bool) return (bool)f;
            return Json.Long(p, items) > 0 || Json.Long(p, bytes) > 0;
        }

        /// <summary>
        /// Port of the agent's Get-HcTrayView: while files move (state syncing, server connected, something left)
        /// the icon is the blue ring "up:&lt;pct&gt;" (upload, 5 % steps) or "down:&lt;pct&gt;" when only downloading and the
        /// tooltip reads "Uploading 12 files - 38 MB left - 72% - ~15 s"; otherwise the state icon and
        /// "Home Cloud: &lt;detail&gt;". progress = the H11 block (upload_items, upload_bytes, upload_pct, upload_eta_s,
        /// download_*; optional up_pending/down_pending/up_display_pct/down_display_pct).
        /// </summary>
        public static TrayView Compute(string state, string detail, Dictionary<string, object> progress, bool serverConnected)
        {
            if (Array.IndexOf(States, state) < 0) state = "starting";
            TrayView view = new TrayView();
            view.Icon = state;
            view.Tooltip = Tooltip(detail);
            if (state != "syncing" || !serverConnected || progress == null) return view;
            string dir, verb;
            long items, bytes;
            double? pct, eta;
            if (Pending(progress, "up_pending", "upload_items", "upload_bytes"))
            {
                dir = "up"; verb = "Uploading";
                items = Json.Long(progress, "upload_items"); bytes = Json.Long(progress, "upload_bytes");
                pct = Json.Num(progress, "up_display_pct") ?? Json.Num(progress, "upload_pct");
                eta = Json.Num(progress, "upload_eta_s");
            }
            else if (Pending(progress, "down_pending", "download_items", "download_bytes"))
            {
                dir = "down"; verb = "Downloading";
                items = Json.Long(progress, "download_items"); bytes = Json.Long(progress, "download_bytes");
                pct = Json.Num(progress, "down_display_pct") ?? Json.Num(progress, "download_pct");
                eta = Json.Num(progress, "download_eta_s");
            }
            else return view;
            double p = pct.HasValue ? pct.Value : 0.0;
            int step = (int)(Math.Floor(p / 5.0) * 5);
            if (step < 0) step = 0;
            if (step > 100) step = 100;
            view.Icon = dir + ":" + step.ToString(CultureInfo.InvariantCulture);
            string head = verb;
            if (items > 0) head += " " + FormatCount(items, "file", "files");
            List<string> parts = new List<string>();
            parts.Add(head);
            if (bytes > 0) parts.Add(FormatBytes(bytes) + " left");
            parts.Add(((long)Math.Floor(p)).ToString(CultureInfo.InvariantCulture) + "%");
            string tip = string.Join(" - ", parts.ToArray());
            string timePart = eta.HasValue ? FormatEta(eta) : (bytes > 0 ? "estimating..." : "");
            if (timePart.Length > 0 && tip.Length + 3 + timePart.Length <= 63) tip += " - " + timePart;
            if (tip.Length > 63) tip = tip.Substring(0, 60).TrimEnd() + "...";
            view.Tooltip = tip;
            return view;
        }
    }
}
