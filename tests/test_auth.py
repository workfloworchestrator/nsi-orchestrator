# Copyright 2026 SURF.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the coarse read/write group authorization gate (auth.py)."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any, cast

import pytest
import strawberry
from _pytest.monkeypatch import MonkeyPatch
from fastapi import HTTPException
from graphql import parse
from graphql.pyutils import Path
from httpx2 import AsyncClient
from oauth2_lib.fastapi import AuthManager, OIDCConfig, OIDCUserModel, RequestPath
from oauth2_lib.settings import oauth2lib_settings
from oauth2_lib.strawberry import IsAuthorizedForMutation, IsAuthorizedForQuery, OauthContext, OauthInfo
from orchestrator.core.graphql.schema import OrchestratorSchema
from starlette.requests import HTTPConnection, Request
from starlette.status import HTTP_401_UNAUTHORIZED
from strawberry.permission import BasePermission

from auth import GroupGate, GroupGateGraphql, NamedEmailUserModel, UserinfoOIDCAuth

OPERATOR = "urn:example:group:operators"
READER = "urn:example:group:users"
OTHER = "urn:example:group:other"
CALLBACK_PATH = "/api/processes/1d1b00ca-9c22-456a-abf2-60024def0764/callback/nMo_Hjo1"
CLAIM = "eduperson_entitlement"


def _conn(path: str = "/api/subscriptions") -> HTTPConnection:
    return HTTPConnection({"type": "http", "headers": [], "path": path})


@pytest.mark.parametrize(
    ("oauth2_active", "user", "expected"),
    [
        pytest.param(False, OIDCUserModel({CLAIM: [OTHER]}), None, id="auth-off-bypasses"),
        pytest.param(True, OIDCUserModel({CLAIM: [OPERATOR]}), True, id="operator-in-list"),
        pytest.param(True, OIDCUserModel({CLAIM: OPERATOR}), True, id="operator-as-bare-string"),
        pytest.param(True, OIDCUserModel({CLAIM: [OTHER, OPERATOR]}), True, id="operator-among-many"),
        pytest.param(True, OIDCUserModel({CLAIM: [OTHER]}), False, id="non-operator-denied"),
        pytest.param(True, OIDCUserModel({CLAIM: [READER]}), False, id="reader-denied"),
        pytest.param(True, OIDCUserModel({CLAIM: []}), False, id="empty-claim-denied"),
        pytest.param(True, OIDCUserModel(), False, id="missing-claim-denied"),
        pytest.param(True, cast(OIDCUserModel, None), False, id="no-user-fails-closed"),
    ],
)
def test_group_gate_rest(
    monkeypatch: MonkeyPatch, oauth2_active: bool, user: OIDCUserModel, expected: bool | None
) -> None:
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_ACTIVE", oauth2_active)
    gate = GroupGate([OPERATOR], CLAIM)
    assert asyncio.run(gate.authorize(_conn(), user)) is expected


@pytest.mark.parametrize(
    "user",
    [OIDCUserModel({CLAIM: [OTHER]}), cast(OIDCUserModel, None)],
    ids=["non-operator", "no-user"],
)
def test_group_gate_bypasses_callback_route(monkeypatch: MonkeyPatch, user: OIDCUserModel) -> None:
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_ACTIVE", True)
    gate = GroupGate([OPERATOR], CLAIM)
    assert asyncio.run(gate.authorize(_conn(CALLBACK_PATH), user)) is None


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        pytest.param(CALLBACK_PATH, True, id="callback-bypassed"),
        pytest.param(CALLBACK_PATH + "/progress", True, id="callback-progress-bypassed"),
        pytest.param("/api/processes/1d1b00ca/resume", False, id="resume-not-bypassed"),
        pytest.param("/api/subscriptions", False, id="other-not-bypassed"),
    ],
)
def test_is_bypassable_request(path: str, expected: bool) -> None:
    request = Request({"type": "http", "headers": [], "path": path})
    assert asyncio.run(_userinfo_auth().is_bypassable_request(request)) is expected


@pytest.mark.parametrize(
    ("oauth2_active", "method", "user", "expected"),
    [
        pytest.param(False, "QUERY", OIDCUserModel({CLAIM: [OTHER]}), None, id="auth-off-bypasses"),
        pytest.param(True, "QUERY", OIDCUserModel({CLAIM: [READER]}), True, id="reader-may-query"),
        pytest.param(True, "QUERY", OIDCUserModel({CLAIM: [OPERATOR]}), True, id="writer-is-implicitly-reader"),
        pytest.param(True, "QUERY", OIDCUserModel({CLAIM: [OTHER]}), False, id="outsider-denied-query"),
        pytest.param(True, "POST", OIDCUserModel({CLAIM: [READER]}), False, id="reader-may-not-mutate"),
        pytest.param(True, "POST", OIDCUserModel({CLAIM: [OPERATOR]}), True, id="operator-may-mutate"),
        pytest.param(True, "SUBSCRIPTION", OIDCUserModel({CLAIM: [READER]}), False, id="unknown-method-uses-write-set"),
        pytest.param(True, "QUERY", cast(OIDCUserModel, None), False, id="no-user-fails-closed"),
    ],
)
def test_group_gate_graphql(
    monkeypatch: MonkeyPatch, oauth2_active: bool, method: str, user: OIDCUserModel, expected: bool | None
) -> None:
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_ACTIVE", oauth2_active)
    gate = GroupGateGraphql([READER], [OPERATOR], CLAIM)
    assert asyncio.run(gate.authorize("/api/graphql", method, user)) is expected


class _FakeGraphqlContext(OauthContext):
    """The real context with authentication stubbed out — only ``get_current_user`` is faked."""

    def __init__(self, user: OIDCUserModel | None, gate: GroupGateGraphql) -> None:
        auth_manager = AuthManager()
        auth_manager.graphql_authorization = gate
        super().__init__(auth_manager)
        self.user = user

    @property
    async def get_current_user(self) -> OIDCUserModel | None:
        return self.user


class _RecordingGraphqlGate(GroupGateGraphql):
    def __init__(self) -> None:
        super().__init__([READER], [OPERATOR], CLAIM)
        self.paths: list[tuple[RequestPath, str]] = []

    async def authorize(self, request: RequestPath, method: str, user: OIDCUserModel) -> bool | None:
        self.paths.append((request, method))
        return await super().authorize(request, method, user)


def _graphql_info(
    user: OIDCUserModel, gate: GroupGateGraphql, *, alias: bool = False, response_key: str | None = None
) -> OauthInfo:
    operation = parse("query { results: subscriptions }" if alias else "query { subscriptions }").definitions[0]
    path = Path(None, response_key or ("results" if alias else "subscriptions"), "Query")
    raw_info = SimpleNamespace(path=path, operation=operation, field_name="subscriptions")
    info = SimpleNamespace(
        path=path, field_name="subscriptions", _raw_info=raw_info, context=_FakeGraphqlContext(user, gate)
    )
    return cast(OauthInfo, info)


@pytest.mark.parametrize(
    ("permission_cls", "user", "expected", "path", "method"),
    [
        pytest.param(
            IsAuthorizedForQuery,
            OIDCUserModel({CLAIM: [READER]}),
            True,
            "/subscriptions/",
            "QUERY",
            id="reader-may-query",
        ),
        pytest.param(
            IsAuthorizedForQuery,
            OIDCUserModel({CLAIM: [OTHER]}),
            False,
            "/subscriptions/",
            "QUERY",
            id="outsider-denied-query",
        ),
        pytest.param(
            IsAuthorizedForMutation,
            OIDCUserModel({CLAIM: [READER]}),
            False,
            "/subscriptions",
            "POST",
            id="reader-may-not-mutate",
        ),
        pytest.param(
            IsAuthorizedForMutation,
            OIDCUserModel({CLAIM: [OPERATOR]}),
            True,
            "/subscriptions",
            "POST",
            id="operator-may-mutate",
        ),
    ],
)
@pytest.mark.parametrize("alias", [False, True], ids=["field", "alias"])
def test_graphql_gate_through_oauth2_lib_permissions(
    monkeypatch: MonkeyPatch,
    permission_cls: type[BasePermission],
    user: OIDCUserModel,
    expected: bool,
    path: str,
    method: str,
    alias: bool,
) -> None:
    """Assert the "QUERY"/"POST" contract the split rests on, by driving oauth2-lib's real classes.

    oauth2-lib hardcodes those literals rather than exporting them, so an upstream rename must break
    a test here instead of silently letting readers mutate. Each pair keeps a control case, since a
    permission class stuck on one answer would otherwise satisfy the other half vacuously.
    """
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_ACTIVE", True)
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_AUTHORIZATION_ACTIVE", True)
    monkeypatch.setattr(oauth2lib_settings, "MUTATIONS_ENABLED", True)
    monkeypatch.setattr(oauth2lib_settings, "SERVICE_NAME", "")
    gate = _RecordingGraphqlGate()
    info = _graphql_info(user, gate, alias=alias)
    # has_permission is declared bool | Awaitable[bool]; both classes under test are async.
    decision = cast(Coroutine[Any, Any, bool], permission_cls().has_permission(None, info))
    assert asyncio.run(decision) is expected
    assert gate.paths == [(path, method)]


def test_graphql_unresolvable_query_path_fails_closed(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_ACTIVE", True)
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_AUTHORIZATION_ACTIVE", True)
    gate = _RecordingGraphqlGate()
    info = _graphql_info(OIDCUserModel({CLAIM: [READER]}), gate, response_key="missing")
    decision = cast(Coroutine[Any, Any, bool], IsAuthorizedForQuery().has_permission(None, info))
    assert asyncio.run(decision) is False
    assert gate.paths == []


@strawberry.federation.type(name="TestEntity", keys=["id"])
class _TestEntity:
    id: strawberry.ID


@strawberry.type
class _TestQuery:
    ok: bool = True


@pytest.fixture(scope="module")
def federation_schema() -> OrchestratorSchema:
    return OrchestratorSchema(query=_TestQuery, types=[_TestEntity])


@pytest.mark.parametrize(
    ("query", "path"),
    [
        pytest.param("{ result: _service { sdl } }", "/_service/", id="service"),
        pytest.param(
            '{ result: _entities(representations: [{__typename: "TestEntity", id: "1"}]) '
            "{ ... on TestEntity { id } } }",
            "/_entities/",
            id="entities",
        ),
    ],
)
@pytest.mark.parametrize(
    ("user", "allowed"),
    [
        pytest.param(OIDCUserModel({CLAIM: [READER]}), True, id="reader"),
        pytest.param(OIDCUserModel({CLAIM: [OTHER]}), False, id="outsider"),
        pytest.param(None, False, id="anonymous"),
    ],
)
def test_graphql_federation_requires_reader(
    monkeypatch: MonkeyPatch,
    federation_schema: OrchestratorSchema,
    query: str,
    path: str,
    user: OIDCUserModel | None,
    allowed: bool,
) -> None:
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_ACTIVE", True)
    monkeypatch.setattr(oauth2lib_settings, "OAUTH2_AUTHORIZATION_ACTIVE", True)
    monkeypatch.setattr(oauth2lib_settings, "SERVICE_NAME", "")
    gate = _RecordingGraphqlGate()
    result = asyncio.run(federation_schema.execute(query, context_value=_FakeGraphqlContext(user, gate)))
    assert (result.errors is None) is allowed
    assert gate.paths == ([(path, "QUERY")] if user else [])


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, object]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, object]:
        return self._payload


class _FakeClient:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _FakeResponse:
        return self._response


def _userinfo_auth(with_config: bool = True) -> UserinfoOIDCAuth:
    auth = UserinfoOIDCAuth(
        openid_url="https://op",
        openid_config_url="https://op/.well-known/openid-configuration",
        resource_server_id="",
        resource_server_secret="",
        oidc_user_model_cls=OIDCUserModel,
    )
    if with_config:
        auth.openid_config = cast(OIDCConfig, SimpleNamespace(userinfo_endpoint="https://op/userinfo"))
    return auth


def test_userinfo_returns_claims_on_200() -> None:
    auth = _userinfo_auth()
    client = cast(AsyncClient, _FakeClient(_FakeResponse(HTTPStatus.OK, {"sub": "u", CLAIM: [OPERATOR]})))
    user = asyncio.run(auth.userinfo(client, "token"))
    assert user.get(CLAIM) == [OPERATOR]


def test_userinfo_raises_401_on_non_200() -> None:
    auth = _userinfo_auth()
    client = cast(AsyncClient, _FakeClient(_FakeResponse(HTTPStatus.UNAUTHORIZED, {})))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(auth.userinfo(client, "token"))
    assert exc.value.status_code == HTTP_401_UNAUTHORIZED


def test_userinfo_raises_503_without_openid_config() -> None:
    auth = _userinfo_auth(with_config=False)
    client = cast(AsyncClient, _FakeClient(_FakeResponse(HTTPStatus.OK, {})))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(auth.userinfo(client, "token"))
    assert exc.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        pytest.param({"name": "Ada Lovelace", "email": "ada@op"}, "Ada Lovelace <ada@op>", id="name-and-email"),
        pytest.param({"name": "Ada Lovelace"}, "Ada Lovelace", id="name-only"),
        pytest.param({"email": "ada@op"}, "ada@op", id="email-only"),
        pytest.param({"sub": "u"}, "u", id="sub-fallback"),
        pytest.param({}, "", id="nothing"),
    ],
)
def test_named_email_user_model_name(claims: dict[str, str], expected: str) -> None:
    assert NamedEmailUserModel(claims).name == expected
