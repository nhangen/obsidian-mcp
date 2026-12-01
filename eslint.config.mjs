export default [{
  files: ["eslint.config.mjs", "monitor.mjs", "{src,scripts,test}/**/*.mjs"],
  rules: {
    "constructor-super": "error",
    "for-direction": "error",
    "no-async-promise-executor": "error",
    "no-constant-binary-expression": "error",
    "no-dupe-args": "error",
    "no-dupe-keys": "error",
    "no-empty": "error",
    "no-func-assign": "error",
    "no-import-assign": "error",
    "no-unreachable": "error",
    "use-isnan": "error",
  },
}];
