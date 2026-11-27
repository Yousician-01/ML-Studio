import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Keep local development from writing unrelated agent instruction files.
  agentRules: false,
  // Release tooling opts in; source CLI/development builds keep their behavior.
  ...(process.env.MLSTUDIO_STANDALONE_BUILD === "1"
    ? { output: "standalone" as const, outputFileTracingRoot: process.cwd() }
    : {}),
};

export default nextConfig;
