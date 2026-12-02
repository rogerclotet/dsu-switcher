import deckyPlugin from "@decky/rollup";

const config = deckyPlugin({});
export default {
  ...config,
  output: { ...config.output, sourcemap: false },
};
