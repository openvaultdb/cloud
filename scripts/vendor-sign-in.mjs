import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

// Keep Go builds self-contained. Copy the npm entry verbatim and use its
// exported CSS as the fallback for browsers without adoptedStyleSheets.
const [version, integrity] = process.argv.slice(2);
if (!/^\d+\.\d+\.\d+$/.test(version) || !/^sha512-[A-Za-z0-9+/]{86}==$/.test(integrity)) {
  throw new Error("Usage: node scripts/vendor-sign-in.mjs <published-version> <npm-sha512-integrity>");
}

const output = new URL("../server/gatewayassets/public/device-assets/v1/vendor/sneat-sign-in/", import.meta.url);
const temp = await mkdtemp(join(tmpdir(), "openvaultdb-cloud-sign-in-"));
try {
  const packed = execFileSync("npm", [
    "pack", `@sneat/auth-ui@${version}`, "--registry=https://registry.npmjs.org",
    "--ignore-scripts", "--prefer-offline", "--silent", "--pack-destination", temp,
  ], { encoding: "utf8" }).trim();
  const tarball = join(temp, packed);
  const bytes = await readFile(tarball);
  const actual = `sha512-${createHash("sha512").update(bytes).digest("base64")}`;
  if (actual !== integrity) throw new Error(`Invalid integrity for @sneat/auth-ui@${version}`);

  const extract = (name) => execFileSync("tar", ["-xOf", tarball, `package/browser/${name}`]);
  const module = extract("main.js");
  const licenses = extract("3rdpartylicenses.txt").toString("utf8").replace(/[ \t]+$/gm, "");
  const { sneatSignInStyles } = await import(`data:text/javascript;base64,${module.toString("base64")}`);
  const assets = {
    "main.js": module,
    "3rdpartylicenses.txt": licenses,
    "sign-in.css": sneatSignInStyles,
  };
  const manifest = {
    package: "@sneat/auth-ui",
    version,
    integrity,
    sha256: Object.fromEntries(Object.entries(assets).map(([name, data]) =>
      [name, createHash("sha256").update(data).digest("hex")])),
  };
  await mkdir(output, { recursive: true });
  for (const [name, data] of Object.entries(assets)) {
    await writeFile(new URL(name, output), data);
  }
  await writeFile(new URL("./sneat-sign-in.release.json", import.meta.url), JSON.stringify(manifest, null, 2) + "\n");
} finally {
  await rm(temp, { recursive: true, force: true });
}
