"""Unit tests for dynamic runtime-manager bearer auth (PAPER-RUNTIME-MANAGER-DYNAMIC-BEARER-20261125)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest import mock

from services.runtime_auth import RuntimeManagerAuthConfig, resolve_runtime_manager_auth
from services.runtime_auth_inbound import (
    AuthError,
    encode_jwt_hs256,
    validate_request_auth,
)


class TestRuntimeManagerDynamicAuth(unittest.TestCase):
    def setUp(self) -> None:
        self.secret = "runtime-manager-dynamic-bearer-test-secret-key-2026"
        self.issuer = "https://auth.pantheon-test.internal"
        self.audience = "pantheon-runtime-manager"
        self.strict_inbound_env = {
            "PANTHEON_RUNTIME_AUTH_MODE": "strict",
            "PANTHEON_RUNTIME_JWT_SECRET": self.secret,
            "PANTHEON_RUNTIME_JWT_ISSUER": self.issuer,
            "PANTHEON_RUNTIME_JWT_AUDIENCE": self.audience,
        }

    def test_hs256_jwt_minting_passes_strict_inbound_validation_across_clock_advances_past_ttl(
        self,
    ) -> None:
        clock_now = [1_700_000_000.0]

        auth = resolve_runtime_manager_auth(
            env={
                "PANTHEON_RUNTIME_MANAGER_TOKEN": "runtime-control-internal",
                "PANTHEON_RUNTIME_JWT_SECRET": self.secret,
                "PANTHEON_RUNTIME_JWT_ISSUER": self.issuer,
                "PANTHEON_RUNTIME_JWT_AUDIENCE": self.audience,
                "PANTHEON_RUNTIME_MANAGER_ACTOR_ID": "paper-fleet-reconciler",
                "PANTHEON_RUNTIME_MANAGER_ROLES": "operator,reviewer",
                "PANTHEON_TENANT_ID": "tenant-dev",
                "PANTHEON_RUNTIME_MANAGER_JWT_TTL_SECONDS": "30",
            },
        )
        self.assertEqual(auth.source, "jwt_mint")
        self.assertTrue(auth.configured)
        self.assertFalse(auth.used_default)

        with mock.patch("time.time", side_effect=lambda: clock_now[0]):
            first_headers = auth.headers()
            ctx_0 = validate_request_auth(
                authorization=first_headers["Authorization"],
                required_roles=("operator",),
                env=self.strict_inbound_env,
                allow_shared_secret=True,
            )
            self.assertEqual(ctx_0.actor_id, "paper-fleet-reconciler")
            self.assertIn("operator", ctx_0.roles)
            self.assertIn("reviewer", ctx_0.roles)
            self.assertEqual(ctx_0.claims["tenant_id"], "tenant-dev")
            self.assertEqual(ctx_0.claims["allowed_tenants"], ["tenant-dev"])
            self.assertEqual(ctx_0.claims["exp"], 1_700_000_030)

            # Advance simulated clock past initial 30s TTL.
            clock_now[0] = 1_700_000_045.0
            with self.assertRaises(AuthError) as expired_ctx:
                validate_request_auth(
                    authorization=first_headers["Authorization"],
                    required_roles=("operator",),
                    env=self.strict_inbound_env,
                    allow_shared_secret=True,
                )
            self.assertEqual(expired_ctx.exception.code, "AUTH_JWT_EXPIRED")
            self.assertEqual(expired_ctx.exception.status_code, 401)

            # Subsequent call on the same auth config mints a fresh token valid at the new clock.
            second_headers = auth.headers()
            self.assertNotEqual(
                second_headers["Authorization"], first_headers["Authorization"]
            )
            ctx_1 = validate_request_auth(
                authorization=second_headers["Authorization"],
                required_roles=("operator",),
                env=self.strict_inbound_env,
                allow_shared_secret=True,
            )
            self.assertEqual(ctx_1.actor_id, "paper-fleet-reconciler")
            self.assertEqual(ctx_1.claims["exp"], 1_700_000_075)

            # Advance clock a second time well past second TTL.
            clock_now[0] = 1_700_000_200.0
            third_headers = auth.headers()
            ctx_2 = validate_request_auth(
                authorization=third_headers["Authorization"],
                required_roles=("operator",),
                env=self.strict_inbound_env,
                allow_shared_secret=True,
            )
            self.assertEqual(ctx_2.actor_id, "paper-fleet-reconciler")
            self.assertEqual(ctx_2.claims["exp"], 1_700_000_230)

    def test_token_file_rereads_on_mtime_and_expiry_across_clock_advances(self) -> None:
        clock_now = [1_700_100_000.0]

        def _mint_file_jwt(sub: str, issued_at: int, ttl: int = 30) -> str:
            return encode_jwt_hs256(
                {
                    "sub": sub,
                    "roles": ["operator"],
                    "tenant_id": "tenant-dev",
                    "allowed_tenants": ["tenant-dev"],
                    "iss": self.issuer,
                    "aud": self.audience,
                    "iat": issued_at,
                    "nbf": issued_at - 5,
                    "exp": issued_at + ttl,
                },
                secret=self.secret,
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            token_path = Path(tmp_dir) / "runtime-manager.token"
            tok_v1 = _mint_file_jwt("file-caller-v1", int(clock_now[0]), ttl=30)
            token_path.write_text(f"{tok_v1}\n", encoding="utf-8")

            with mock.patch("time.time", side_effect=lambda: clock_now[0]):
                auth = resolve_runtime_manager_auth(
                    env={"PANTHEON_RUNTIME_MANAGER_TOKEN_FILE": str(token_path)}
                )
                self.assertEqual(auth.source, "token_file")
                hdr_v1 = auth.headers()
                ctx_v1 = validate_request_auth(
                    authorization=hdr_v1["Authorization"],
                    required_roles=("operator",),
                    env=self.strict_inbound_env,
                    allow_shared_secret=True,
                )
                self.assertEqual(ctx_v1.actor_id, "file-caller-v1")

                # Rotate file on disk and advance clock past v1 TTL (mtime change + expiry).
                clock_now[0] = 1_700_100_040.0
                tok_v2 = _mint_file_jwt("file-caller-v2", int(clock_now[0]), ttl=30)
                token_path.write_text(f"{tok_v2}\n", encoding="utf-8")

                with self.assertRaises(AuthError) as expired_v1:
                    validate_request_auth(
                        authorization=hdr_v1["Authorization"],
                        required_roles=("operator",),
                        env=self.strict_inbound_env,
                        allow_shared_secret=True,
                    )
                self.assertEqual(expired_v1.exception.code, "AUTH_JWT_EXPIRED")

                hdr_v2 = auth.headers()
                ctx_v2 = validate_request_auth(
                    authorization=hdr_v2["Authorization"],
                    required_roles=("operator",),
                    env=self.strict_inbound_env,
                    allow_shared_secret=True,
                )
                self.assertEqual(ctx_v2.actor_id, "file-caller-v2")

                # Expiry-triggered re-read even when mtime is forced identical to cached mtime.
                st_before = token_path.stat()
                clock_now[0] = 1_700_100_085.0
                tok_v3 = _mint_file_jwt("file-caller-v3", int(clock_now[0]), ttl=30)
                token_path.write_text(f"{tok_v3}\n", encoding="utf-8")
                os.utime(
                    token_path,
                    ns=(st_before.st_atime_ns, st_before.st_mtime_ns),
                )

                hdr_v3 = auth.headers()
                ctx_v3 = validate_request_auth(
                    authorization=hdr_v3["Authorization"],
                    required_roles=("operator",),
                    env=self.strict_inbound_env,
                    allow_shared_secret=True,
                )
                self.assertEqual(ctx_v3.actor_id, "file-caller-v3")

    def test_static_tokens_require_explicit_local_overrides(self) -> None:
        # 1. Explicit token argument overrides env secret/file.
        arg_auth = resolve_runtime_manager_auth(
            token="local-test-actor:operator",
            env={"PANTHEON_RUNTIME_JWT_SECRET": self.secret},
        )
        self.assertEqual(arg_auth.source, "argument")
        self.assertEqual(
            arg_auth.headers(),
            {"Authorization": "Bearer local-test-actor:operator"},
        )
        ctx_arg = validate_request_auth(
            authorization=arg_auth.headers()["Authorization"],
            required_roles=("operator",),
            env={"PANTHEON_RUNTIME_AUTH_MODE": "permissive"},
        )
        self.assertEqual(ctx_arg.actor_id, "local-test-actor")

        # 2. Static env token when no JWT secret or token file is configured.
        env_auth = resolve_runtime_manager_auth(
            env={"PANTHEON_RUNTIME_MANAGER_TOKEN": "env-operator:operator"}
        )
        self.assertEqual(env_auth.source, "env")
        self.assertFalse(env_auth.used_default)
        ctx_env = validate_request_auth(
            authorization=env_auth.headers()["Authorization"],
            required_roles=("operator",),
            env={"PANTHEON_RUNTIME_AUTH_MODE": "permissive"},
        )
        self.assertEqual(ctx_env.actor_id, "env-operator")

    def test_missing_signing_settings_never_create_an_unsigned_bearer(self) -> None:
        for env in ({}, {
            "PANTHEON_RUNTIME_MANAGER_ACTOR_ID": "paper-signal-producer",
            "PANTHEON_RUNTIME_MANAGER_ROLES": "operator",
            "PANTHEON_RUNTIME_JWT_SECRET": "  ",
        }):
            with self.subTest(keys=list(env)):
                auth = resolve_runtime_manager_auth(env=env)
                self.assertFalse(auth.configured)
                self.assertEqual(auth.token, "")
                with self.assertRaisesRegex(ValueError, "not configured"):
                    auth.headers()

    def test_strict_rejects_unsigned_bearers(self) -> None:
        for token in ("runtime-control-internal", "local-test-actor:operator"):
            with self.subTest(token=token), self.assertRaises(AuthError) as rejected:
                validate_request_auth(
                    authorization=f"Bearer {token}",
                    required_roles=("operator",),
                    env=self.strict_inbound_env,
                    allow_shared_secret=True,
                )
            self.assertEqual(rejected.exception.status_code, 401)
            self.assertEqual(rejected.exception.code, "AUTH_TOKEN_FORMAT")

    def test_paper_requests_refresh_signed_bearers_at_default_expiry(self) -> None:
        from services.execution.lean_runtime.paper_signal_producer import (
            fetch_eligible_paper_bindings,
        )
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            InMemoryFencedLeaderStore,
            PaperFleetReconciler,
        )

        def verify(header: str):
            return validate_request_auth(
                authorization=header,
                required_roles=("operator",),
                env=self.strict_inbound_env,
                allow_shared_secret=True,
            )

        url = "http://runtime-manager.invalid"
        for actor in ("paper-fleet-reconciler", "paper-signal-producer"):
            env = {
                **self.strict_inbound_env,
                "PANTHEON_RUNTIME_MANAGER_ACTOR_ID": actor,
                "PANTHEON_RUNTIME_MANAGER_ROLES": "operator",
                "PANTHEON_TENANT_ID": "tenant-dev",
            }
            with (
                self.subTest(actor=actor),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("time.time", return_value=1_700_000_000) as clock,
                mock.patch("urllib.request.urlopen") as transport,
            ):
                response = transport.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = b'{"bindings": [], "excluded": []}'
                if actor == "paper-fleet-reconciler":
                    fetch = PaperFleetReconciler(
                        runtime_manager_url=url, leader_store=InMemoryFencedLeaderStore()
                    )._fetch_fleet_state
                else:
                    fetch = partial(
                        fetch_eligible_paper_bindings,
                        url,
                        auth=resolve_runtime_manager_auth(),
                        raise_on_error=True,
                    )

                self.assertIsNotNone(fetch())
                first = transport.call_args.args[0].get_header("Authorization")
                ctx = verify(first)
                self.assertEqual(ctx.actor_id, actor)
                self.assertEqual(ctx.roles, {"operator"})
                self.assertEqual(ctx.claims["allowed_tenants"], ["tenant-dev"])
                self.assertEqual(ctx.claims["exp"] - ctx.claims["iat"], 120)
                clock.return_value = ctx.claims["exp"]
                with self.assertRaises(AuthError) as expired:
                    verify(first)
                self.assertEqual(expired.exception.code, "AUTH_JWT_EXPIRED")
                self.assertIsNotNone(fetch())
                renewed = verify(transport.call_args.args[0].get_header("Authorization"))
                self.assertEqual(renewed.actor_id, actor)
                self.assertEqual(renewed.claims["iat"], ctx.claims["exp"])

    def test_status_dict_and_repr_never_expose_secret_or_bearer_token(self) -> None:
        auth = resolve_runtime_manager_auth(
            env={
                "PANTHEON_RUNTIME_JWT_SECRET": self.secret,
                "PANTHEON_RUNTIME_MANAGER_ACTOR_ID": "paper-signal-producer",
                "PANTHEON_RUNTIME_MANAGER_ROLES": "operator",
            }
        )
        minted_token = str(auth.token)
        status_json = json.dumps(auth.status_dict())
        repr_text = repr(auth)

        self.assertNotIn(self.secret, status_json)
        self.assertNotIn(minted_token, status_json)
        self.assertNotIn(self.secret, repr_text)
        self.assertNotIn(minted_token, repr_text)


if __name__ == "__main__":
    unittest.main()
