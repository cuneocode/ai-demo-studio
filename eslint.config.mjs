import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";
import nextTs from "eslint-config-next/typescript";

const eslintConfig = defineConfig([
  ...nextVitals,
  ...nextTs,
  // Override default ignores of eslint-config-next.
  globalIgnores([
    // Default ignores of eslint-config-next:
    ".next/**",
    ".studio/**",
    "out/**",
    "build/**",
    "next-env.d.ts",
    "services/**/.venv/**",
    // The interbank lab's standalone dashboard has its own toolchain and builds in Docker.
    "demos/interbank-a2a/backend/demo/ui/**",
    "output/**",
    "public/vendor/**",
  ]),
]);

export default eslintConfig;
