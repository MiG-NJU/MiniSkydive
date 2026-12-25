import { build } from "esbuild";
import { writeFileSync } from "node:fs";

const result = await build({
  entryPoints: ["pet.ts"], outfile: "host/web/pet.js", bundle: true, minify: true,
  target: "es2022", metafile: true, legalComments: "inline",
  plugins: [{
    name: "mini-only",
    setup(api) {
      // No custom characters, fishing, handover scenes or optional downloads.
      api.onResolve({ filter: /.*/ }, args => {
        if (args.kind === "dynamic-import") return { path: "optional", namespace: "stub" };
      });
      api.onResolve({ filter: /\/audio$/ }, () => ({ path: "audio", namespace: "stub" }));
      api.onLoad({ filter: /.*/, namespace: "stub" }, ({ path }) => ({
        contents: path === "audio"
          ? "export const catAudio = new Proxy({}, {get:()=>()=>{}}); export const sampleTailYowlMouth=()=>0;"
          : "export default {};"
      }));
    }
  }]
});
const inputs = Object.keys(result.metafile.inputs);
for (const name of inputs) {
  if (/keycat|src\/(main|audio|agentCompanion)\.ts|\/assets\/|\.(mp3|wav|ogg|webp|png|glb)$/i.test(name)
      || (name.startsWith("node_modules/") && !name.startsWith("node_modules/three/"))) {
    throw new Error("Unexpected web dependency: " + name);
  }
}
writeFileSync("WEB_INPUTS.txt", inputs.sort().join("\n") + "\n");
