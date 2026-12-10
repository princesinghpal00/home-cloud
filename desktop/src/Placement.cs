// Home Cloud desktop app - remembered window size/position/maximized (data\window.json).
using System;
using System.Collections.Generic;
using System.Drawing;

namespace HomeCloud
{
    public sealed class Placement
    {
        public Rectangle Bounds;
        public bool Maximized;

        public static Placement Load(string file)
        {
            Dictionary<string, object> d = Json.ReadFile(file);
            if (d == null) return null;
            long w = Json.Long(d, "w"), h = Json.Long(d, "h");
            if (w <= 0 || h <= 0 || w > 100000 || h > 100000) return null;
            Placement p = new Placement();
            p.Bounds = new Rectangle((int)Json.Long(d, "x"), (int)Json.Long(d, "y"), (int)w, (int)h);
            p.Maximized = Json.Bool(d, "maximized");
            return p;
        }

        public void Save(string file)
        {
            try
            {
                Json.WriteFileAtomic(file, Json.Obj("x", Bounds.X, "y", Bounds.Y, "w", Bounds.Width, "h", Bounds.Height,
                    "maximized", Maximized));
            }
            catch (Exception e) { Log.Write("window placement not saved: {0}", e.Message); }
        }

        /// <summary>
        /// Makes a remembered rectangle usable on the screens there are now: at least min (but not larger than the
        /// largest working area), and at least a 120x40 part of its top edge on some screen; otherwise centred on the
        /// first working area. Pure (tested by --selftest).
        /// </summary>
        public static Rectangle Clamp(Rectangle r, Rectangle[] areas, Size min)
        {
            if (areas == null || areas.Length == 0) areas = new Rectangle[] { new Rectangle(0, 0, 1920, 1040) };
            Rectangle biggest = areas[0];
            foreach (Rectangle a in areas) if (a.Width * (long)a.Height > biggest.Width * (long)biggest.Height) biggest = a;
            int w = Math.Max(r.Width, min.Width), h = Math.Max(r.Height, min.Height);
            w = Math.Min(w, Math.Max(min.Width, biggest.Width));
            h = Math.Min(h, Math.Max(min.Height, biggest.Height));
            Rectangle res = new Rectangle(r.X, r.Y, w, h);
            Rectangle top = new Rectangle(res.X, res.Y, res.Width, 40);
            foreach (Rectangle a in areas)
            {
                Rectangle i = Rectangle.Intersect(a, top);
                if (i.Width >= 120 && i.Height >= 20 && res.Y >= a.Y - 10) return res;
            }
            Rectangle first = areas[0];
            int cw = Math.Min(w, first.Width), ch = Math.Min(h, first.Height);
            return new Rectangle(first.X + (first.Width - cw) / 2, first.Y + (first.Height - ch) / 2, cw, ch);
        }
    }
}
