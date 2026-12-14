// Immutable embedded asset policy inputs. Actual HTTP behavior is exercised
// by the native gateway httptest suite.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";


const read = (path) => readFile(new URL(`../${path}`, import.meta.url), "utf8");
test("_redirects sends the bare origin to the device page", async () => {
  const rules = (await read("server/gatewayassets/public/_redirects")).split("\n").filter((line) => line.trim() && !line.startsWith("#"));
  assert.deepEqual(rules, ["/ /device/ 302"]);
});

test("_headers carries the page security headers and the discovery metadata type", async () => {
  const headers = await read("server/gatewayassets/public/_headers");
  const all = headers.slice(headers.indexOf("/*\n"), headers.indexOf("\n\n", headers.indexOf("/*\n")));
  for (const want of [
    "Referrer-Policy: no-referrer", "X-Content-Type-Options: nosniff", "X-Frame-Options: DENY",
    "Content-Security-Policy: default-src 'self'; script-src 'self' https://www.gstatic.com https://apis.google.com;",
    "frame-src https://auth.sneat.co;", "frame-ancestors 'none'",
  ]) assert.ok(all.includes(want), want);
  assert.match(headers, /\/\.well-known\/oauth-authorization-server\n {2}Content-Type: application\/json; charset=utf-8\n {2}Cache-Control: no-store/u);
  assert.match(headers, /https:\/\/ovdb\.demodb\.dev\/\*\n {2}X-Robots-Tag: noindex/u);
});

test("OAuth discovery metadata names the public origin", async () => {
  const origin = "https://cloud.openvaultdb.com";
  assert.deepEqual(JSON.parse(await read("server/gatewayassets/public/.well-known/oauth-authorization-server")), {
    issuer: origin,
    device_authorization_endpoint: `${origin}/oauth/device/code`,
    token_endpoint: `${origin}/oauth/token`,
    revocation_endpoint: `${origin}/oauth/revoke`,
    grant_types_supported: ["urn:ietf:params:oauth:grant-type:device_code"],
    token_endpoint_auth_methods_supported: ["none"],
    scopes_supported: ["account:read", "databases:read"],
  });
});

test("the embedded sign-in bundle, CSS and notices match the pinned npm release", async () => {
  const manifest = JSON.parse(await read("scripts/sneat-sign-in.release.json"));
  assert.deepEqual(Object.keys(manifest.sha256).sort(), ["3rdpartylicenses.txt", "main.js", "sign-in.css"]);
  for (const [name, digest] of Object.entries(manifest.sha256)) {
    const bytes = await readFile(new URL(`../server/gatewayassets/public/device-assets/v1/vendor/sneat-sign-in/${name}`, import.meta.url));
    assert.equal(createHash("sha256").update(bytes).digest("hex"), digest, name);
  }
});

test("both device pages use one versioned directory for the entire local module and style graph", async () => {
  const files = "server/gatewayassets/public";
  const prefix = "/device-assets/v1/";
  const origin = "https://cloud.openvaultdb.com";
  const seen = new Set();

  async function checkAsset(path) {
    assert.ok(path.startsWith(prefix), path);
    if (seen.has(path)) return;
    seen.add(path);
    const source = await read(files + path);
    if (!path.endsWith(".js")) return;
    const imports = source.matchAll(/(?:\bfrom\s+|\bimport\s*(?:\(\s*)?)["']([^"']+)["']/gu);
    for (const [, specifier] of imports) {
      const resolved = new URL(specifier, origin + path);
      if (resolved.origin === origin) await checkAsset(resolved.pathname);
    }
  }

  for (const page of ["device", "devices"]) {
    const html = await read(`${files}/${page}/index.html`);
    const urls = Array.from(html.matchAll(/(?:src|href|stylesheet)="(\/[^"]+?\.(?:js|css))"/gu), ([, path]) => path);
    assert.deepEqual(urls.sort(), [`${prefix}${page}.js`, `${prefix}styles.css`, `${prefix}vendor/sneat-sign-in/sign-in.css`]);
    for (const path of urls) await checkAsset(path);
  }
  for (const dependency of ["firebase-auth.js", "device-sign-in.js", "device-presentation.js", "device-view.js", "vendor/sneat-sign-in/main.js"]) {
    assert.ok(seen.has(prefix + dependency), dependency);
  }
});
