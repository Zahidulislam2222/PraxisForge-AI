import qrcode from "qrcode-generator";

/** The authenticator link (otpauth://…) as a QR code an authenticator app can scan. Drawn as SVG
 * squares from the module matrix: no generated markup is injected into the page. */
export function SetupQr({ uri, label }: { uri: string; label: string }) {
  const qr = qrcode(0, "M");
  qr.addData(uri);
  qr.make();
  const count = qr.getModuleCount();
  const quiet = 4; // the standard four-module margin scanners need
  const size = count + quiet * 2;
  let path = "";
  for (let row = 0; row < count; row += 1) {
    for (let col = 0; col < count; col += 1) {
      if (qr.isDark(row, col)) path += `M${col + quiet} ${row + quiet}h1v1h-1z`;
    }
  }
  return (
    <svg
      className="access-qr"
      role="img"
      aria-label={label}
      viewBox={`0 0 ${size} ${size}`}
      shapeRendering="crispEdges"
    >
      <rect width={size} height={size} fill="#ffffff" />
      <path d={path} fill="#000000" />
    </svg>
  );
}
