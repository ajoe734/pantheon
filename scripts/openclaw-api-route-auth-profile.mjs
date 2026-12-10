// Registers / removes ONE keyRef-only auth profile for an API route through the
// public plugin SDK. Run inside the one-off configure container:
//   node --input-type=module -e "<this file>" upsert <provider> <ENV_NAME>
//   node --input-type=module -e "<this file>" remove <provider>
// upsert prints the {profiles, order} config fragment for the caller to write.
// The credential is {type: api_key, provider, keyRef: {source: env, provider:
// default, id: ENV_NAME}}: the key value is never read, logged or persisted.
const [action, provider, envName] = process.argv.slice(1);
const sdkModule = (process.env.OPENCLAW_PROVIDER_AUTH_MODULE || "").trim() || "openclaw/plugin-sdk/provider-auth";
const sdk = await import(sdkModule);
const profileId = `${provider}:pantheon-env`;
if (!provider || !["upsert", "remove"].includes(action)) throw new Error("usage: upsert|remove <provider> [env]");
if (action === "remove") {
  await sdk.removeProviderAuthProfilesWithLock({ provider });
  process.stdout.write(JSON.stringify({ profileId, provider }));
} else {
  if (!/^[A-Z][A-Z0-9_]*$/.test(envName || "")) throw new Error("env name required");
  await sdk.upsertAuthProfileWithLock({
    profileId,
    credential: { type: "api_key", provider, keyRef: { source: "env", provider: "default", id: envName } },
  });
  const cfg = sdk.applyAuthProfileConfig({}, { profileId, provider, mode: "api_key", preferProfileFirst: true });
  process.stdout.write(JSON.stringify({ profileId, provider, auth: cfg.auth || {} }));
}
