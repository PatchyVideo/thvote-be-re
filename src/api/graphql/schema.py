"""GraphQL Schema definition with query-amplification & introspection guards."""

import logging
from datetime import datetime
from typing import Iterator

import strawberry
from graphql import GraphQLError
from graphql.validation import NoSchemaIntrospectionCustomRule
from strawberry.extensions import (
    MaxAliasesLimiter,
    MaxTokensLimiter,
    QueryDepthLimiter,
    SchemaExtension,
)
from strawberry.types import ExecutionContext

from src.common.config import get_settings
from src.common.middleware.client_ip import request_var

from .resolvers.questionnaire_v2 import PaperV2Mutation, PaperV2Query
from .resolvers.result import ResultQuery
from .resolvers.result_compat import ResultCompatQuery
from .resolvers.submit_bridge import SubmitBridgeMutation, SubmitBridgeQuery
from .resolvers.user import UserMutation
from .types import DateTimeUtc

# M-1: prevent anonymous query amplification (deep nesting / alias fan-out /
# huge ASTs) while keeping generous headroom for real frontend queries and
# allowing __schema introspection when EXPOSE_API_DOCS=true (test codegen).
GRAPHQL_MAX_DEPTH = 10
GRAPHQL_MAX_ALIASES = 15
GRAPHQL_MAX_TOKENS = 1000


class _ConditionalDisableIntrospection(SchemaExtension):
    """Disable __schema/__type introspection whenever EXPOSE_API_DOCS is false."""

    def on_operation(self) -> Iterator[None]:
        if not get_settings().expose_api_docs:
            self.execution_context.validation_rules = (
                self.execution_context.validation_rules
                + (NoSchemaIntrospectionCustomRule,)
            )
        yield


@strawberry.type
class Query(ResultQuery, ResultCompatQuery, SubmitBridgeQuery, PaperV2Query):
    """Root GraphQL Query."""

    pass


@strawberry.type
class Mutation(SubmitBridgeMutation, UserMutation, PaperV2Mutation):
    """Root GraphQL Mutation."""

    pass


class _Schema(strawberry.Schema):

    def process_errors(
        self,
        errors: list[GraphQLError],
        execution_context: ExecutionContext | None = None,
    ) -> None:
        # Strawberry's default logger includes query excerpts and inline credentials.
        request = request_var.get()
        request_id = getattr(request.state, "request_id", None) if request else None
        for error in errors:
            cause = error.original_error or error
            logging.getLogger(__name__).warning(
                "GraphQL error request_id=%s error_type=%s",
                request_id,
                type(cause).__name__,
            )


schema = _Schema(
    query=Query,
    mutation=Mutation,
    scalar_overrides={datetime: DateTimeUtc},
    extensions=[
        _ConditionalDisableIntrospection,
        QueryDepthLimiter(
            max_depth=GRAPHQL_MAX_DEPTH,
            should_ignore=lambda ctx: ctx.field_name.startswith("__"),
        ),
        MaxAliasesLimiter(max_alias_count=GRAPHQL_MAX_ALIASES),
        MaxTokensLimiter(max_token_count=GRAPHQL_MAX_TOKENS),
    ],
)
