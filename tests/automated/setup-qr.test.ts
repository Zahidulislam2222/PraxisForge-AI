import { createElement } from "react";
import { renderToString } from "react-dom/server";
import qrcode from "qrcode-generator";
import { describe, expect, it } from "vitest";
import { SetupQr } from "../../src/components/setup-qr";

// Synthetic key (never a real account): the shape the API's /mfa/enroll returns.
const uri =
  "otpauth://totp/PraxisForge:person%40example.test?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=PraxisForge&digits=6&period=30";

function render(link: string) {
  return renderToString(
    createElement(SetupQr, { uri: link, label: "QR code" }),
  );
}

describe("two-step setup QR code", () => {
  it("draws the authenticator link as a labelled image with the scanner margin", () => {
    const html = render(uri);
    const qr = qrcode(0, "M");
    qr.addData(uri);
    qr.make();
    const size = qr.getModuleCount() + 8;
    expect(html).toContain('role="img"');
    expect(html).toContain('aria-label="QR code"');
    expect(html).toContain(`viewBox="0 0 ${size} ${size}"`);
    // Top-left finder pattern starts right after the four-module margin.
    expect(html).toContain("M4 4h1v1h-1z");
    // Every dark module of the encoder's matrix is drawn, and nothing else.
    let dark = 0;
    for (let row = 0; row < qr.getModuleCount(); row += 1)
      for (let col = 0; col < qr.getModuleCount(); col += 1)
        if (qr.isDark(row, col)) dark += 1;
    expect(html.match(/h1v1h-1z/g)?.length).toBe(dark);
  });

  it("gives a different code for a different key", () => {
    expect(render(uri)).not.toBe(render(uri.replace("JBSWY3DP", "KRSXG5CT")));
  });
});
