// Home Cloud desktop app - draws the app icon (desktop\src\HomeCloud.ico) programmatically. C# 5.
// Used by desktop\build.ps1 (-Icon, or when the .ico is missing):
//   IconGen.exe <out.ico> [preview.png]
// A rounded blue square with a white cloud. Sizes 16, 20, 24, 32, 40, 48, 64 (32-bit DIB with alpha) and 256 (PNG).
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;

static class IconGen
{
    static int Main(string[] args)
    {
        if (args.Length < 1)
        {
            Console.Error.WriteLine("usage: IconGen <out.ico> [preview.png]");
            return 2;
        }
        int[] sizes = { 16, 20, 24, 32, 40, 48, 64, 256 };
        List<byte[]> images = new List<byte[]>();
        foreach (int s in sizes)
        {
            using (Bitmap b = Draw(s)) images.Add(s >= 256 ? Png(b) : Dib(b));
        }
        string tmp = args[0] + ".tmp";
        using (FileStream fs = new FileStream(tmp, FileMode.Create, FileAccess.Write))
        using (BinaryWriter w = new BinaryWriter(fs))
        {
            w.Write((ushort)0);
            w.Write((ushort)1);
            w.Write((ushort)sizes.Length);
            int offset = 6 + 16 * sizes.Length;
            for (int i = 0; i < sizes.Length; i++)
            {
                int s = sizes[i];
                w.Write((byte)(s >= 256 ? 0 : s));
                w.Write((byte)(s >= 256 ? 0 : s));
                w.Write((byte)0);
                w.Write((byte)0);
                w.Write((ushort)1);
                w.Write((ushort)32);
                w.Write((uint)images[i].Length);
                w.Write((uint)offset);
                offset += images[i].Length;
            }
            foreach (byte[] img in images) w.Write(img);
        }
        if (File.Exists(args[0])) File.Delete(args[0]);
        File.Move(tmp, args[0]);
        if (args.Length > 1)
        {
            using (Bitmap b = Draw(256)) b.Save(args[1], ImageFormat.Png);
        }
        Console.WriteLine("icon written: " + args[0]);
        return 0;
    }

    static GraphicsPath RoundRect(RectangleF r, float rad)
    {
        GraphicsPath p = new GraphicsPath();
        float d = rad * 2;
        p.AddArc(r.X, r.Y, d, d, 180, 90);
        p.AddArc(r.Right - d, r.Y, d, d, 270, 90);
        p.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
        p.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
        p.CloseFigure();
        return p;
    }

    public static Bitmap Draw(int size)
    {
        Bitmap bmp = new Bitmap(size, size, PixelFormat.Format32bppArgb);
        float s = size;
        using (Graphics g = Graphics.FromImage(bmp))
        {
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.PixelOffsetMode = PixelOffsetMode.HighQuality;
            g.Clear(Color.Transparent);
            float inset = size <= 20 ? 0f : s * 0.03f;
            RectangleF box = new RectangleF(inset, inset, s - 2 * inset, s - 2 * inset);
            using (GraphicsPath bg = RoundRect(box, s * 0.22f))
            using (LinearGradientBrush br = new LinearGradientBrush(new PointF(0, 0), new PointF(0, s),
                Color.FromArgb(0x4C, 0x9A, 0xFF), Color.FromArgb(0x1F, 0x4F, 0xC8)))
            {
                g.FillPath(br, bg);
            }
            // the cloud: three puffs on a rounded base
            using (GraphicsPath cloud = new GraphicsPath())
            {
                cloud.FillMode = FillMode.Winding;
                cloud.AddEllipse(s * 0.20f, s * 0.42f, s * 0.30f, s * 0.30f);
                cloud.AddEllipse(s * 0.34f, s * 0.24f, s * 0.38f, s * 0.38f);
                cloud.AddEllipse(s * 0.56f, s * 0.40f, s * 0.26f, s * 0.26f);
                using (GraphicsPath basePath = RoundRect(new RectangleF(s * 0.20f, s * 0.52f, s * 0.62f, s * 0.20f), s * 0.10f))
                    cloud.AddPath(basePath, false);
                using (SolidBrush white = new SolidBrush(Color.White)) g.FillPath(white, cloud);
            }
            // a small house roof line inside the cloud (from 32 px up; too small to read below)
            if (size >= 32)
            {
                using (Pen pen = new Pen(Color.FromArgb(0x1F, 0x4F, 0xC8), Math.Max(1.5f, s * 0.045f)))
                {
                    pen.LineJoin = LineJoin.Round;
                    pen.StartCap = LineCap.Round;
                    pen.EndCap = LineCap.Round;
                    g.DrawLines(pen, new PointF[] {
                        new PointF(s * 0.40f, s * 0.53f), new PointF(s * 0.51f, s * 0.43f), new PointF(s * 0.62f, s * 0.53f) });
                    g.DrawLines(pen, new PointF[] {
                        new PointF(s * 0.44f, s * 0.50f), new PointF(s * 0.44f, s * 0.64f), new PointF(s * 0.58f, s * 0.64f),
                        new PointF(s * 0.58f, s * 0.50f) });
                }
            }
        }
        return bmp;
    }

    static byte[] Png(Bitmap b)
    {
        using (MemoryStream ms = new MemoryStream())
        {
            b.Save(ms, ImageFormat.Png);
            return ms.ToArray();
        }
    }

    /// <summary>32-bit BGRA DIB (bottom-up) + AND mask, as an .ico image entry.</summary>
    static byte[] Dib(Bitmap b)
    {
        int w = b.Width, h = b.Height;
        int maskRow = ((w + 31) / 32) * 4;
        byte[] pixels = new byte[w * h * 4];
        BitmapData bd = b.LockBits(new Rectangle(0, 0, w, h), ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        try
        {
            for (int y = 0; y < h; y++)
                Marshal.Copy(new IntPtr(bd.Scan0.ToInt64() + (long)y * bd.Stride), pixels, y * w * 4, w * 4);
        }
        finally { b.UnlockBits(bd); }
        using (MemoryStream ms = new MemoryStream())
        using (BinaryWriter wr = new BinaryWriter(ms))
        {
            wr.Write(40); wr.Write(w); wr.Write(h * 2); wr.Write((ushort)1); wr.Write((ushort)32);
            wr.Write(0); wr.Write(w * h * 4 + maskRow * h); wr.Write(0); wr.Write(0); wr.Write(0); wr.Write(0);
            for (int y = h - 1; y >= 0; y--) wr.Write(pixels, y * w * 4, w * 4);
            for (int y = h - 1; y >= 0; y--)
            {
                byte[] row = new byte[maskRow];
                for (int x = 0; x < w; x++)
                    if (pixels[(y * w + x) * 4 + 3] == 0) row[x / 8] |= (byte)(0x80 >> (x % 8));
                wr.Write(row);
            }
            wr.Flush();
            return ms.ToArray();
        }
    }
}
