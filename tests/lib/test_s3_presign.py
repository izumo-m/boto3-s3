"""Unit tests for ``S3.presign`` request shaping and error model.

aws-cli parity facts asserted here (aws-cli PresignCommand,
``awscli/customizations/s3/subcommands.py:1028-1063``):

- pure client-side computation: ``generate_presigned_url`` is the only call;
- the ``s3://`` scheme is optional, and ``expires_in`` passes through with no
  range validation (0 / negative / over S3's 604800 maximum all sign);
- an empty bucket or key fails botocore's client-side parameter validation,
  surfaced as ``ValidationError`` (the ``s3_errors`` ParamValidationError
  branch) - what the CLI's rc-252 parity rests on;
- ``method="put_object"`` is the library's permissive superset (aws-cli only
  signs ``get_object``), and any other value is refused before signing.
"""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ParamValidationError

from boto3_s3 import (
    S3,
    BatchError,
    Boto3S3Error,
    ConfigurationError,
    InvalidValueError,
    S3Storage,
    ValidationError,
    s3storage,
)


class _FakePresignClient:
    """Fake covering the presign wire surface (generate_presigned_url)."""

    def __init__(self, *, url: str = "https://signed.example/x", error: Exception | None = None):
        self.url = url
        self.error = error
        self.calls: list[tuple[str, dict[str, Any], int]] = []

    def generate_presigned_url(self, method: str, **kwargs: Any) -> str:
        self.calls.append((method, kwargs["Params"], kwargs["ExpiresIn"]))
        if self.error is not None:
            raise self.error
        return self.url


def _storage(target: str, client: Any) -> S3Storage:
    return S3Storage(target, client=client)


class TestPresign:
    def test_signs_get_object_with_defaults(self) -> None:
        client = _FakePresignClient()
        url = S3().presign(_storage("s3://bucket/some/key.txt", client))
        assert url == client.url
        assert client.calls == [("get_object", {"Bucket": "bucket", "Key": "some/key.txt"}, 3600)]

    def test_scheme_is_optional(self) -> None:
        client = _FakePresignClient()
        S3().presign(_storage("bucket/key", client))
        assert client.calls[0][1] == {"Bucket": "bucket", "Key": "key"}

    def test_expires_in_passes_through_unvalidated(self) -> None:
        client = _FakePresignClient()
        s3 = S3()
        for value in (0, -1, 604801):
            s3.presign(_storage("s3://b/k", client), expires_in=value)
        assert [call[2] for call in client.calls] == [0, -1, 604801]

    def test_put_object_method_is_the_library_superset(self) -> None:
        client = _FakePresignClient()
        S3().presign(_storage("s3://b/k", client), method="put_object")
        assert client.calls[0][0] == "put_object"

    def test_url_returned_unchanged(self) -> None:
        client = _FakePresignClient(url="https://x.example/y?sig=1")
        assert S3().presign(_storage("s3://b/k", client)) == "https://x.example/y?sig=1"

    def test_directory_bucket_refused_on_a_botocore_without_s3express(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Below botocore 1.33.2 a --x-s3 bucket would be signed as an ordinary
        # one, a URL that cannot work; the operation refuses it instead, before
        # any client call (s3._validate_storage).
        import botocore.utils

        monkeypatch.delattr(botocore.utils, "S3ExpressIdentityResolver")
        monkeypatch.setattr(s3storage, "version", lambda _name: "1.31.0")
        client = _FakePresignClient()
        with pytest.raises(ConfigurationError, match=r"1\.33\.2") as exc_info:
            S3().presign(_storage("s3://demo--usw2-az1--x-s3/key", client))
        assert (exc_info.value.operation, exc_info.value.bucket) == (
            "presign",
            "demo--usw2-az1--x-s3",
        )
        assert client.calls == []

    def test_invalid_target_type_raises_validation_error(self) -> None:
        with pytest.raises(ValidationError):
            S3().presign(123)  # pyright: ignore[reportArgumentType]

    @pytest.mark.parametrize(
        "method", ["delete_object", "no_such_method", pytest.param("", id="empty")]
    )
    def test_unsupported_method_raises_validation_error(self, method: str) -> None:
        # Only the two documented values sign. Without this check any other
        # client method taking Bucket/Key ("delete_object") would sign an
        # undocumented operation - and, the SigV4 forcing having been
        # registered for PutObject, sign it as the deprecated SigV2.
        client = _FakePresignClient()
        with pytest.raises(ValidationError) as excinfo:
            S3().presign(_storage("s3://b/k", client), method=method)  # pyright: ignore[reportArgumentType]
        assert type(excinfo.value) is ValidationError
        assert str(excinfo.value) == f"Invalid method value: {method!r}"
        assert excinfo.value.operation == "presign"
        assert excinfo.value.__cause__ is None  # no underlying exception
        assert client.calls == []  # refused before signing

    def test_default_client_signs_sigv4_not_legacy_sigv2(self) -> None:
        # Real botocore (no fake): left alone, a default us-east-1 client
        # downgrades a presigned URL to the deprecated SigV2
        # (AWSAccessKeyId/Signature/Expires), which a SigV4-only bucket
        # rejects. The library forces SigV4 to match `aws s3 presign`, and
        # restores the client's own signing afterwards (no leak).
        import boto3

        session = boto3.session.Session(
            aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
            aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        )
        client = session.client("s3", region_name="us-east-1")
        # Sanity: the bare client really does downgrade here.
        bare = client.generate_presigned_url(
            "get_object", Params={"Bucket": "b", "Key": "k"}, ExpiresIn=60
        )
        assert "AWSAccessKeyId=" in bare and "X-Amz-Signature=" not in bare

        url = S3().presign(S3Storage("s3://b/k", client=client))
        assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url
        assert "X-Amz-Signature=" in url

        # The override is scoped to the call: the client's own default returns.
        after = client.generate_presigned_url(
            "get_object", Params={"Bucket": "b", "Key": "k"}, ExpiresIn=60
        )
        assert "AWSAccessKeyId=" in after and "X-Amz-Signature=" not in after

    @pytest.mark.parametrize("signature_version", [None, "v4", "s3v4"])
    def test_symmetric_sigv4_is_signed_as_aws_cli_signs_it(
        self, signature_version: str | None
    ) -> None:
        # aws-cli's bundled botocore signs with the pure-Python query signer;
        # the installed botocore swaps in awscrt's whenever it is importable,
        # whose query order differs. Measured on the pinned aws-cli:
        # Algorithm, Credential, Date, Expires, SignedHeaders, Signature.
        import urllib.parse

        import boto3
        from botocore.config import Config

        session = boto3.session.Session(
            aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
            aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        )
        config = Config(signature_version=signature_version) if signature_version else None
        client = session.client("s3", region_name="eu-west-1", config=config)
        url = S3().presign(S3Storage("s3://b/k", client=client), expires_in=60)
        query = urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)
        assert [key for key, _ in query] == [
            "X-Amz-Algorithm",
            "X-Amz-Credential",
            "X-Amz-Date",
            "X-Amz-Expires",
            "X-Amz-SignedHeaders",
            "X-Amz-Signature",
        ]
        assert dict(query)["X-Amz-Expires"] == "60"

    @pytest.mark.parametrize("expires_in", [0, -5])
    def test_a_non_positive_expiry_is_signed_as_given(self, expires_in: int) -> None:
        # aws-cli signs any integer (measured: rc 0, X-Amz-Expires=0 / -5);
        # only awscrt's signer refuses one, and it no longer signs SigV4 here.
        import boto3

        session = boto3.session.Session(
            aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
            aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        )
        client = session.client("s3", region_name="eu-west-1")
        url = S3().presign(S3Storage("s3://b/k", client=client), expires_in=expires_in)
        assert f"X-Amz-Expires={expires_in}&" in url

    def test_the_signing_is_scoped_to_the_call(self) -> None:
        # Both handlers come off again: the client's own presign afterwards
        # is botocore's, and its regular requests were never touched.
        import boto3

        session = boto3.session.Session(
            aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
            aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        )
        client = session.client("s3", region_name="us-east-1")
        S3().presign(S3Storage("s3://b/k", client=client))
        after = client.generate_presigned_url(
            "get_object", Params={"Bucket": "b", "Key": "k"}, ExpiresIn=60
        )
        assert "AWSAccessKeyId=" in after

    def test_explicit_sigv4_client_is_unchanged(self) -> None:
        # A client already pinned to s3v4 resolves the s3v4 signer, which the
        # override returns unchanged. Compare the signature *scheme* (the query
        # parameter keys), not the whole URL, whose Date/Signature move with
        # wall-clock time.
        import urllib.parse

        import boto3
        from botocore.config import Config

        session = boto3.session.Session(
            aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
            aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        )
        client = session.client(
            "s3", region_name="us-east-1", config=Config(signature_version="s3v4")
        )

        def param_keys(url: str) -> set[str]:
            return {k for k, _ in urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)}

        pinned = client.generate_presigned_url(
            "get_object", Params={"Bucket": "b", "Key": "k"}, ExpiresIn=3600
        )
        via_library = S3().presign(S3Storage("s3://b/k", client=client))
        assert param_keys(via_library) == param_keys(pinned)
        assert "X-Amz-Algorithm" in param_keys(via_library)  # SigV4, not downgraded


class TestPresignOnASharedClient:
    """The expiry signed is the call's own, whatever else presigns on the client.

    `S3.presign` signs through handlers it registers on the client for the
    call, so the presigns that overlap it, on another thread or nested in it,
    run past them too.
    Real botocore, no request sent.
    """

    @staticmethod
    def _client() -> Any:
        import boto3
        from botocore.config import Config

        # Pinned to s3v4 so that botocore's own presign carries X-Amz-Expires.
        return boto3.session.Session(
            aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
            aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        ).client("s3", region_name="us-east-1", config=Config(signature_version="s3v4"))

    @staticmethod
    def _expiry(url: str) -> str:
        import urllib.parse

        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        assert "X-Amz-Signature" in query
        return query["X-Amz-Expires"][0]

    @pytest.mark.parametrize("through", ["library", "botocore"])
    def test_an_overlapping_presign_keeps_its_own_expiry(self, through: str) -> None:
        # The seven-day presign is held inside its call, its handlers on the
        # client, while a 60-second one is made on this thread: signed by the
        # other's handlers it would be a seven-day URL.
        import threading
        from concurrent.futures import ThreadPoolExecutor

        client = self._client()
        inside, resume = threading.Event(), threading.Event()

        def hold(params: dict[str, Any], **_kwargs: Any) -> None:
            if params["Key"] == "long":
                inside.set()
                assert resume.wait(30)

        client.meta.events.register("provide-client-params.s3.GetObject", hold)
        with ThreadPoolExecutor(1) as pool:
            long = pool.submit(
                S3().presign, S3Storage("s3://b/long", client=client), expires_in=604800
            )
            try:
                assert inside.wait(30)
                if through == "library":
                    short = S3().presign(S3Storage("s3://b/short", client=client), expires_in=60)
                else:
                    short = client.generate_presigned_url(
                        "get_object", Params={"Bucket": "b", "Key": "short"}, ExpiresIn=60
                    )
            finally:
                resume.set()
            assert (self._expiry(short), self._expiry(long.result(30))) == ("60", "604800")

    def test_a_nested_presign_keeps_its_own_expiry(self) -> None:
        client = self._client()
        nested: list[str] = []

        def presign_another(params: dict[str, Any], **_kwargs: Any) -> None:
            if params["Key"] == "long":
                nested.append(S3().presign(S3Storage("s3://b/short", client=client), expires_in=60))

        client.meta.events.register("provide-client-params.s3.GetObject", presign_another)
        long = S3().presign(S3Storage("s3://b/long", client=client), expires_in=604800)
        assert [self._expiry(url) for url in (*nested, long)] == ["60", "604800"]

    def test_a_nested_presign_of_the_same_params_dict_keeps_its_own_expiry(self) -> None:
        # The dict that identifies the call's request, reused by a handler.
        client = self._client()
        nested: list[str] = []

        def presign_again(params: dict[str, Any], **_kwargs: Any) -> None:
            if not nested:
                nested.append("")
                nested[0] = client.generate_presigned_url("get_object", Params=params, ExpiresIn=60)

        client.meta.events.register("provide-client-params.s3.GetObject", presign_again)
        long = S3().presign(S3Storage("s3://b/k", client=client), expires_in=604800)
        assert [self._expiry(url) for url in (*nested, long)] == ["60", "604800"]

    def test_a_handler_replacing_the_request_context_leaves_the_url_signed(self) -> None:
        client = self._client()

        def replace_context(request: Any, **_kwargs: Any) -> None:
            request.context = dict(request.context)

        client.meta.events.register("before-sign.s3.GetObject", replace_context)
        url = S3().presign(S3Storage("s3://b/k", client=client), expires_in=60)
        assert self._expiry(url) == "60"

    def test_a_presign_after_an_interrupted_one_keeps_its_own_expiry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Ctrl-C landing as the last handler has just been registered.
        client = self._client()
        register_last = client.meta.events.register_last

        def interrupted(*args: Any, **kwargs: Any) -> None:
            register_last(*args, **kwargs)
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(client.meta.events, "register_last", interrupted)
            with pytest.raises(KeyboardInterrupt):
                S3().presign(S3Storage("s3://b/k", client=client), expires_in=604800)
        url = S3().presign(S3Storage("s3://b/k", client=client), expires_in=60)
        assert self._expiry(url) == "60"

    def test_the_handlers_of_an_ended_call_sign_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # botocore caches an event's handlers, and a thread filling that cache
        # as they are unregistered can put them back (measured under load).
        # Never unregistering them is that race, held open.
        client = self._client()
        with monkeypatch.context() as patch:
            patch.setattr(client.meta.events, "unregister", lambda *_args, **_kwargs: None)
            S3().presign(S3Storage("s3://b/k", client=client), expires_in=604800)
        url = S3().presign(S3Storage("s3://b/k", client=client), expires_in=60)
        assert self._expiry(url) == "60"


class TestPresignEndpointRegion:
    """The URL names the client's own region, like ``aws s3 presign``.

    Real botocore (no fake): its presign path asks the endpoint resolver for
    the ``aws-global`` region, so a bare non-us-east-1 client signs a
    ``s3.amazonaws.com`` host while carrying that region in its credential
    scope. aws-cli's bundled botocore has no such step. Each expectation below
    was measured against the pinned aws-cli.
    """

    @staticmethod
    def _client(region: str, **config: object) -> object:
        import boto3
        from botocore.config import Config

        session = boto3.session.Session(
            aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
            aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        )
        return session.client("s3", region_name=region, config=Config(**config) if config else None)

    @staticmethod
    def _host(url: str) -> str:
        import urllib.parse

        return urllib.parse.urlsplit(url).netloc

    def test_non_us_east_1_signs_the_regional_host(self) -> None:
        client = self._client("eu-west-1")
        # Sanity: the bare client really does fall back to the global host.
        bare = client.generate_presigned_url(  # pyright: ignore[reportAttributeAccessIssue]
            "get_object", Params={"Bucket": "bkt", "Key": "k"}, ExpiresIn=60
        )
        assert self._host(bare) == "bkt.s3.amazonaws.com"

        url = S3().presign(S3Storage("s3://bkt/k", client=client))
        assert self._host(url) == "bkt.s3.eu-west-1.amazonaws.com"
        assert "%2Feu-west-1%2Fs3%2Faws4_request" in url  # scope unchanged

        # Scoped to the call: the client's own default returns.
        after = client.generate_presigned_url(  # pyright: ignore[reportAttributeAccessIssue]
            "get_object", Params={"Bucket": "bkt", "Key": "k"}, ExpiresIn=60
        )
        assert self._host(after) == "bkt.s3.amazonaws.com"

    @pytest.mark.parametrize("setting", [None, "legacy", "regional"])
    def test_us_east_1_signs_the_regional_host(self, setting: str | None) -> None:
        # aws-cli has no `us_east_1_regional_endpoint`: its presign names the
        # regional host (measured), where botocore's legacy default - and an
        # explicit legacy - name the global one.
        config = {"s3": {"us_east_1_regional_endpoint": setting}} if setting else {}
        client = self._client("us-east-1", **config)
        url = S3().presign(S3Storage("s3://bkt/k", client=client))
        assert self._host(url) == "bkt.s3.us-east-1.amazonaws.com"
        if setting != "regional":
            # The client's own resolution is untouched: its requests, and a
            # bare presign, still name the global host.
            bare = client.generate_presigned_url(  # pyright: ignore[reportAttributeAccessIssue]
                "get_object", Params={"Bucket": "bkt", "Key": "k"}, ExpiresIn=60
            )
            assert self._host(bare) == "bkt.s3.amazonaws.com"

    def test_shapes_botocore_already_exempts_are_unchanged(self) -> None:
        # dualstack and an explicit addressing style never set the flag; a
        # DNS-incompatible name forces path style, which botocore's own
        # handler already excludes. All three match aws-cli before and after.
        dualstack = self._client("eu-west-1", s3={"use_dualstack_endpoint": True})
        assert (
            self._host(S3().presign(S3Storage("s3://bkt/k", client=dualstack)))
            == "bkt.s3.dualstack.eu-west-1.amazonaws.com"
        )
        path = self._client("eu-west-1", s3={"addressing_style": "path"})
        assert (
            self._host(S3().presign(S3Storage("s3://bkt/k", client=path)))
            == "s3.eu-west-1.amazonaws.com"
        )
        dotted = self._client("eu-west-1")
        assert (
            self._host(S3().presign(S3Storage("s3://my.dotted.bucket/k", client=dotted)))
            == "s3.eu-west-1.amazonaws.com"
        )

    def test_explicit_endpoint_url_still_wins(self) -> None:
        import boto3

        session = boto3.session.Session(
            aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
            aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        )
        client = session.client("s3", region_name="eu-west-1", endpoint_url="http://127.0.0.1:9000")
        url = S3().presign(S3Storage("s3://bkt/k", client=client))
        assert self._host(url) == "127.0.0.1:9000"


class TestPresignErrors:
    def test_param_validation_error_becomes_validation_error(self) -> None:
        cause = ParamValidationError(report='Invalid bucket name ""')
        client = _FakePresignClient(error=cause)
        with pytest.raises(ValidationError) as excinfo:
            S3().presign(_storage("s3://b/k", client))
        assert excinfo.value.__cause__ is cause
        assert not isinstance(excinfo.value, BatchError)
        assert "Invalid bucket name" in str(excinfo.value)
        assert excinfo.value.operation == "presign"

    def test_a_non_botocore_exception_is_wrapped_with_its_cause(self) -> None:
        cause = ValueError("a signer's own rejection")
        client = _FakePresignClient(error=cause)
        with pytest.raises(Boto3S3Error) as excinfo:
            S3().presign(_storage("s3://b/k", client))
        assert type(excinfo.value) is Boto3S3Error
        assert excinfo.value.__cause__ is cause
        assert (excinfo.value.operation, excinfo.value.bucket, excinfo.value.key) == (
            "presign",
            "b",
            "k",
        )

    @pytest.mark.parametrize("expires_in", [0, -1])
    def test_the_crt_signers_refusal_is_an_invalid_value(self, expires_in: int) -> None:
        # The CRT signer refuses a non-positive expiry with awscrt's bare
        # AssertionError; it is reported as the value's failure, cause kept.
        refusal = AssertionError()
        client = _FakePresignClient(error=refusal)
        with pytest.raises(InvalidValueError, match="expires_in") as info:
            S3().presign(_storage("s3://b/k", client), expires_in=expires_in)
        assert info.value.__cause__ is refusal
        assert (info.value.operation, info.value.bucket, info.value.key) == ("presign", "b", "k")

    def test_another_assertion_passes_through(self) -> None:
        # Only a non-positive expiry names what the signer refused; with a
        # positive one the assertion is a bug or a test double's guard.
        client = _FakePresignClient(error=AssertionError("guard"))
        with pytest.raises(AssertionError, match="guard"):
            S3().presign(_storage("s3://b/k", client), expires_in=60)

    def test_empty_key_fails_real_botocore_validation(self) -> None:
        # Real botocore (no fake): presign validates the request shape
        # client-side with no HTTP, so this runs offline. The CLI's rc-252
        # parity for `presign s3://bucket` rests on exactly this error.
        import boto3

        client = boto3.session.Session().client("s3", region_name="us-east-1")
        with pytest.raises(ValidationError) as excinfo:
            S3().presign(S3Storage("s3://bucket-only", client=client))
        assert isinstance(excinfo.value.__cause__, ParamValidationError)

    def test_empty_bucket_fails_real_botocore_validation(self) -> None:
        import boto3

        client = boto3.session.Session().client("s3", region_name="us-east-1")
        with pytest.raises(ValidationError) as excinfo:
            S3().presign(S3Storage("s3://", client=client))
        assert isinstance(excinfo.value.__cause__, ParamValidationError)
