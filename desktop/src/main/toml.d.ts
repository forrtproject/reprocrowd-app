/** A TOML file's text (esbuild's text loader; see scripts/build.mjs). */
declare module "*.toml" {
  const text: string;
  export default text;
}
