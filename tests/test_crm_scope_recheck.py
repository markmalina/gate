"""G1: repeated local keys do not establish ownership of a person or timeline."""

from dataclasses import replace

import pytest

import test_relationship_crm_repository as crm


@pytest.fixture
def anyio_backend():
    return "asyncio"


def interaction():
    return crm.RelationshipInteraction(
        workspace_key="mark",
        space_key="personal",
        relationship_key="anna-personal",
        person_key="anna",
        interaction_key="fixture",
        kind=crm.RelationshipInteractionKind.MESSAGE,
        direction=crm.InteractionDirection.INBOUND,
        occurred_at=crm.NOW,
    )


@pytest.fixture
async def scope_store(anyio_backend):
    repo = crm.FakeRelationshipCrmRepository()
    service = crm.RelationshipCrmCoreService(repo)
    scope = crm.RelationshipCrmScope("mark", "personal")
    await service.register_space(crm.space())
    await service.register_person(scope=scope, person=crm.person())
    await service.register_relationship(crm.relationship())
    return repo, service, scope


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["person", "record", "timeline"])
async def test_removed_space_stops_replay_before_repository_effect(scope_store, operation):
    repo, service, scope = scope_store
    repo.spaces.clear()
    repo.calls.clear()
    with pytest.raises(crm.RelationshipCrmDomainError, match="relationship_space_not_found"):
        if operation == "person":
            await service.register_person(scope=scope, person=crm.person())
        elif operation == "record":
            await service.record_interaction(interaction())
        else:
            await service.timeline(scope=scope, relationship_key="anna-personal")
    assert repo.calls == [("get_space", "mark", "personal")]
    assert not repo.interactions


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["record", "timeline"])
@pytest.mark.parametrize("field", ["workspace_key", "space_key", "relationship_key"])
async def test_wrong_repository_binding_is_not_authority(scope_store, operation, field):
    repo, service, scope = scope_store
    repo.relationships[("mark", "personal", "anna-personal")] = replace(
        crm.relationship(),
        **{field: "other"},
    )
    with pytest.raises(
        crm.RelationshipCrmDomainError, match="relationship_repository_scope_violation"
    ):
        if operation == "record":
            await service.record_interaction(interaction())
        else:
            await service.timeline(scope=scope, relationship_key="anna-personal")
    assert not repo.interactions
    assert ("list_interactions", "mark", "personal") not in repo.calls


@pytest.mark.anyio
async def test_same_local_key_cannot_reference_foreign_person(scope_store):
    repo, service, _ = scope_store
    repo.relationships.clear()
    repo.people[("mark", "anna")] = crm.person("other")
    with pytest.raises(
        crm.RelationshipCrmDomainError, match="relationship_repository_scope_violation"
    ):
        await service.register_relationship(crm.relationship())
    assert not repo.relationships


@pytest.mark.anyio
async def test_timeline_does_not_disclose_a_different_person(scope_store):
    repo, service, scope = scope_store
    repo.interactions[("mark", "personal", "anna-personal")] = [
        replace(interaction(), person_key="other"),
    ]
    with pytest.raises(
        crm.RelationshipCrmDomainError, match="relationship_repository_scope_violation"
    ):
        await service.timeline(scope=scope, relationship_key="anna-personal")


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["person", "record", "timeline"])
async def test_space_removed_during_lookup_blocks_result_and_write(
    scope_store, monkeypatch, operation
):
    repo, service, scope = scope_store
    method = {
        "person": "get_person",
        "record": "get_relationship",
        "timeline": "list_interactions",
    }[operation]
    original = getattr(repo, method)

    async def disappear(**kwargs):
        result = await original(**kwargs)
        repo.spaces.clear()
        return result

    monkeypatch.setattr(repo, method, disappear)
    with pytest.raises(crm.RelationshipCrmDomainError, match="relationship_space_not_found"):
        if operation == "person":
            await service.register_person(scope=scope, person=crm.person())
        elif operation == "record":
            await service.record_interaction(interaction())
        else:
            await service.timeline(scope=scope, relationship_key="anna-personal")
    assert not repo.interactions


@pytest.mark.anyio
async def test_identical_local_keys_are_isolated_across_workspaces(scope_store):
    repo, service, scope = scope_store
    other = crm.RelationshipCrmScope("other", "personal")
    await service.register_space(crm.space("other"))
    await service.register_person(scope=other, person=crm.person("other"))
    await service.register_relationship(crm.relationship("other"))
    item = replace(interaction(), workspace_key="other", summary="other fixture")
    await service.record_interaction(item)
    assert await service.timeline(scope=scope, relationship_key="anna-personal") == ()
    assert await service.timeline(scope=other, relationship_key="anna-personal") == (item,)
