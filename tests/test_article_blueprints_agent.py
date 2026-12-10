import pytest
import asyncio
from src.agents.article_blueprints_agent.state import BlueprintsGraphState
from src.agents.article_blueprints_agent.nodes.synthesize_blueprints_node import synthesize_blueprints_node
from src.agents.article_blueprints_agent.nodes.enrich_blueprints_node import enrich_blueprints_node
from src.agents.article_blueprints_agent.nodes.format_output_node import format_output_node
from src.agents.article_blueprints_agent.nodes.web_search_blueprints_node import web_search_blueprints_node
from src.agents.article_blueprints_agent.agent import ArticleBlueprintsAgent
from unittest.mock import patch, AsyncMock

@pytest.fixture
def base_state():
    return BlueprintsGraphState(
        new_blueprints=[
            {
                "id": "bp-1",
                "is_new": True,
                "cluster_items": [
                    {"vendor_code": "A1", "article_name": "Test Art 1"},
                    {"vendor_code": "A2", "article_name": "Test Art 2"}
                ]
            }
        ],
        categories={"Cat": {"description": "desc", "sub_categories": {}}},
        brand_name="TestBrand"
    )

@pytest.mark.asyncio
async def test_web_search_blueprints_node_success(base_state):
    mock_raw = "<NAME>Official Name</NAME><DESCRIPTION>Official Desc</DESCRIPTION>"
    
    with patch("src.agents.article_blueprints_agent.nodes.web_search_blueprints_node.LLMClient") as MockClient:
        mock_inst = MockClient.return_value
        mock_inst.call_with_grounding = AsyncMock(return_value=(mock_raw, ["http://example.com"]))
        
        res = await web_search_blueprints_node(base_state)
        
        mock_inst.call_with_grounding.assert_called_once()
        
    bps = res["new_blueprints"]
    assert len(bps) == 1
    for item in bps[0]["cluster_items"]:
        assert item["article_name"] == "Official Name"
        assert item["article_description"] == "Official Desc"

@pytest.mark.asyncio
async def test_web_search_blueprints_node_fallback(base_state):
    # description is missing in base_state cluster_items, let's just assert fallback to vendor code
    with patch("src.agents.article_blueprints_agent.nodes.web_search_blueprints_node.LLMClient") as MockClient:
        mock_inst = MockClient.return_value
        mock_inst.call_with_grounding = AsyncMock(side_effect=Exception("Timeout"))
        
        res = await web_search_blueprints_node(base_state)
        
    bps = res["new_blueprints"]
    assert len(res["warnings"]) == 1
    for item in bps[0]["cluster_items"]:
        # fallback is description (or article_name) if exists, else f"{brand} {vendor_code}".strip()
        # vendor_code is A1, brand is TestBrand, article_name is "Test Art 1"
        # so fallback name is "Test Art 1"
        assert item["article_name"] == "Test Art 1"
        assert item["article_description"] == "Test Art 1"

@pytest.mark.asyncio
async def test_synthesize_blueprints_node(base_state, monkeypatch):
    async def mock_call(*args, **kwargs):
        return '{"article_name": "Synth Name", "description": "Synth Desc", "dimensions": {"width_cm": 10, "height_cm": 20, "depth_cm": 30}}'
    monkeypatch.setattr("src.agents.article_blueprints_agent.nodes.synthesize_blueprints_node.LLMClient.call", mock_call)
    
    res = await synthesize_blueprints_node(base_state)
    assert len(res["new_blueprints"]) == 1
    bp = res["new_blueprints"][0]
    assert bp["article_name"] == "Synth Name"
    assert bp["description"] == "Synth Desc"
    assert '"width_cm":10.0' in bp["dimensions"]

@pytest.mark.asyncio
async def test_enrich_blueprints_node(base_state, monkeypatch):
    base_state.new_blueprints[0]["article_name"] = "Synth Name"
    base_state.new_blueprints[0]["description"] = "Synth Desc"
    
    async def mock_call(*args, **kwargs):
        return '{"category": "Cat", "sub_category": "Sub", "extended_description": "Ext Desc", "tags": ["tag1"], "materials": ["mat1"]}'
    monkeypatch.setattr("src.agents.article_blueprints_agent.nodes.enrich_blueprints_node.LLMClient.call", mock_call)
    
    res = await enrich_blueprints_node(base_state)
    bp = res["new_blueprints"][0]
    assert bp["category"] == "Cat"
    assert bp["extended_description"] == "Ext Desc"

def test_format_output_node(base_state):
    base_state.new_blueprints[0]["article_name"] = "Name"
    base_state.new_blueprints[0]["description"] = "Desc"
    
    res = format_output_node(base_state)
    assert len(res["output_blueprints"]) == 1
    assert res["output_blueprints"][0]["article_name"] == "Name"
    
    assert len(res["output_items"]) == 2
    assert res["output_items"][0]["article_blueprint_id"] == "bp-1"
    assert res["output_items"][0]["vendor_code"] == "A1"

@pytest.mark.asyncio
async def test_agent_end_to_end(monkeypatch):
    async def mock_llm_call(*args, **kwargs):
        stage = kwargs.get("pipeline_stage", "")
        if "Synthesis" in stage:
            return '{"article_name": "Synth Name", "description": "Synth Desc", "dimensions": null}'
        else:
            return '{"category": "Cat", "sub_category": "Sub", "extended_description": "Ext Desc", "tags": [], "materials": []}'
            
    monkeypatch.setattr("src.agents.llm_client.LLMClient.call", mock_llm_call)
    
    agent = ArticleBlueprintsAgent()
    res = await agent.aexecute({
        "new_blueprints": [
            {"id": "bp-x", "is_new": True, "cluster_items": [{"vendor_code": "V1"}]}
        ],
        "categories": {}
    })
    
    assert len(res["items"]) == 1
    assert res["items"][0]["article_blueprint_id"] == "bp-x"
    assert len(res["blueprints"]) == 1
    assert res["blueprints"][0]["article_name"] == "Synth Name"

@pytest.mark.asyncio
async def test_synthesize_blueprints_node_uses_article_description(monkeypatch):
    captured_prompt = {}

    async def mock_call(*args, **kwargs):
        captured_prompt["prompt"] = kwargs.get("prompt", "")
        return '{"article_name": "Portafoglio The Bridge", "description": "Portafoglio compatto in pelle", "dimensions": null}'

    monkeypatch.setattr("src.agents.article_blueprints_agent.nodes.synthesize_blueprints_node.LLMClient.call", mock_call)

    state = BlueprintsGraphState(
        new_blueprints=[
            {
                "id": "bp-wallet",
                "is_new": True,
                "cluster_items": [
                    {
                        "vendor_code": "01423401",
                        "article_name": "The Bridge Story Donna",
                        "article_description": "Portafoglio da donna in pelle con patta e scomparti per carte",
                    }
                ],
            }
        ],
        categories={},
        brand_name="The Bridge",
    )

    res = await synthesize_blueprints_node(state)
    assert len(res["new_blueprints"]) == 1
    assert "Portafoglio da donna in pelle con patta e scomparti per carte" in captured_prompt["prompt"]
    assert res["new_blueprints"][0]["description"] == "Portafoglio compatto in pelle"

@pytest.mark.asyncio
async def test_web_search_to_synthesize_pipeline_preserves_description(monkeypatch):
    mock_raw = "<NAME>The Bridge Story Donna</NAME><DESCRIPTION>Portafoglio da donna in cuoio con chiusura a patta.</DESCRIPTION>"

    with patch("src.agents.article_blueprints_agent.nodes.web_search_blueprints_node.LLMClient") as MockClient:
        mock_inst = MockClient.return_value
        mock_inst.call_with_grounding = AsyncMock(return_value=(mock_raw, ["http://thebridge.it"]))

        initial_state = BlueprintsGraphState(
            new_blueprints=[
                {
                    "id": "bp-tb-1",
                    "is_new": True,
                    "cluster_items": [
                        {"vendor_code": "01423401", "article_name": "The Bridge 01423401"}
                    ],
                }
            ],
            categories={},
            brand_name="The Bridge",
        )

        search_res = await web_search_blueprints_node(initial_state)

    # Verify both article_description and description are populated on cluster items
    cluster_items = search_res["new_blueprints"][0]["cluster_items"]
    assert cluster_items[0]["article_description"] == "Portafoglio da donna in cuoio con chiusura a patta."
    assert cluster_items[0]["description"] == "Portafoglio da donna in cuoio con chiusura a patta."

    # Now pass output to synthesize_blueprints_node
    captured_prompt = {}

    async def mock_synth_call(*args, **kwargs):
        captured_prompt["prompt"] = kwargs.get("prompt", "")
        return '{"article_name": "The Bridge Story Donna", "description": "Portafoglio in cuoio con patta", "dimensions": null}'

    monkeypatch.setattr("src.agents.article_blueprints_agent.nodes.synthesize_blueprints_node.LLMClient.call", mock_synth_call)

    synth_state = BlueprintsGraphState(
        new_blueprints=search_res["new_blueprints"],
        categories={},
        brand_name="The Bridge",
    )
    synth_res = await synthesize_blueprints_node(synth_state)
    assert len(synth_res["new_blueprints"]) == 1
    assert "Portafoglio da donna in cuoio con chiusura a patta." in captured_prompt["prompt"]
    assert synth_res["new_blueprints"][0]["description"] == "Portafoglio in cuoio con patta"


def test_format_output_node_preserves_metadata_for_existing_blueprints():
    state = BlueprintsGraphState(
        output_blueprints=[
            {
                "id": "bp-existing-1",
                "is_new": False,
                "article_name": "Mandarina Duck MD20",
                "description": "Shoulder bag",
                "extended_description": "Iconic MD20 shoulder bag with mitrix texture.",
                "tags": ["borsa", "tracolla", "md20"],
                "materials": ["mitrix", "polyester"],
                "dimensions": {"width_cm": 30, "height_cm": 25, "depth_cm": 10},
                "category": {"id": "cat-1", "description": "Borse"},
                "sub_category": {"id": "cat-2", "description": "Tracolle"},
                "cluster_items": [
                    {"vendor_code": "P10QMT56651", "article_name": "Mandarina Duck MD20", "colors": ["nero"], "quantity": 2}
                ],
            }
        ],
        new_blueprints=[],
        categories={},
        brand_name="Mandarina Duck",
    )
    res = format_output_node(state)
    assert len(res["output_blueprints"]) == 1
    bp = res["output_blueprints"][0]
    assert bp["is_new"] is False
    assert bp["tags"] == ["borsa", "tracolla", "md20"]
    assert bp["materials"] == ["mitrix", "polyester"]
    assert bp["extended_description"] == "Iconic MD20 shoulder bag with mitrix texture."
    assert bp["category"] == {"id": "cat-1", "description": "Borse"}
    assert bp["sub_category"] == {"id": "cat-2", "description": "Tracolle"}


def test_parse_name_and_desc_respects_found_false():
    from src.agents.article_blueprints_agent.nodes.web_search_blueprints_node import _parse_name_and_desc

    raw = "<FOUND>false</FOUND>\n<NAME>Hallucinated Name</NAME>\n<DESCRIPTION>Hallucinated Desc</DESCRIPTION>"
    name, desc = _parse_name_and_desc(raw, "Fallback Name", "Fallback Desc")
    assert name == "Fallback Name"
    assert desc == "Fallback Desc"


@pytest.mark.asyncio
async def test_web_search_blueprints_node_uses_cascading_search_strategy():
    with patch("src.agents.article_blueprints_agent.nodes.web_search_blueprints_node.LLMClient") as MockClient:
        mock_inst = MockClient.return_value
        mock_inst.call_with_grounding = AsyncMock(
            return_value=("<FOUND>true</FOUND><NAME>Ynot? Street</NAME><DESCRIPTION>Borsa a tracolla</DESCRIPTION>", ["https://www.ynot.it/street"])
        )

        state = BlueprintsGraphState(
            new_blueprints=[
                {
                    "id": "bp-ynot",
                    "cluster_items": [{"vendor_code": "STE008F7", "article_name": "Medium bag"}],
                }
            ],
            categories={},
            brand_name="Ynot? Milano",
        )
        await web_search_blueprints_node(state)

        call_kwargs = mock_inst.call_with_grounding.call_args.kwargs
        assert call_kwargs["max_output_tokens"] == 4096
        assert call_kwargs["thinking_level"] == "LOW"
        prompt = call_kwargs["prompt"]
        assert "1. Primo tentativo: Ynot? Milano Medium bag STE008F7" in prompt
        assert "2. Secondo tentativo (se il primo non dà risultati pertinenti): Ynot? Milano STE008F7" in prompt
        assert "3. Ultimo tentativo: STE008F7 Ynot?" in prompt


def test_centralized_prompts_repository_exports_all_non_empty_prompts():
    import src.utils.prompts as prompts_mod

    expected_names = [
        "DATA_EXTRACTION_CLEANUP_SYSTEM_PROMPT",
        "DATA_EXTRACTION_JSON_SYSTEM_PROMPT",
        "BLUEPRINTS_WEB_SEARCH_SYSTEM_PROMPT",
        "BLUEPRINTS_DB_MATCH_SYSTEM_PROMPT",
        "BLUEPRINTS_CLUSTER_VALIDATION_SYSTEM_PROMPT",
        "BLUEPRINTS_SYNTHESIS_SYSTEM_PROMPT",
        "BLUEPRINTS_ENRICHMENT_SYSTEM_PROMPT",
        "ORACLE_TYPOLOGY_SYSTEM_PROMPT",
        "ORACLE_LINE_SYSTEM_PROMPT",
        "ORACLE_SIZE_SYSTEM_PROMPT",
        "ORACLE_MATERIAL_SYSTEM_PROMPT",
        "ORACLE_CONSTRUCTION_SYSTEM_PROMPT",
        "PHOTO_QUERY_GEN_SYSTEM_PROMPT",
        "PHOTO_GROUNDED_SEARCH_SYSTEM_PROMPT",
        "CODES_PATTERN_ANALYSIS_SYSTEM_PROMPT",
        "CODES_REGEX_SYNTHESIS_SYSTEM_PROMPT",
        "BLUEPRINT_REVISION_EXPLANATION_SYSTEM_PROMPT",
        "SALES_CHAT_QUERY_PLAN_SYSTEM_PROMPT",
        "SALES_CHAT_COLOR_FILTER_SYSTEM_PROMPT",
        "SALES_CHAT_ANSWER_SYNTHESIS_SYSTEM_PROMPT",
        "WAREHOUSE_SEARCH_QUERY_PLAN_SYSTEM_PROMPT",
        "WAREHOUSE_SEARCH_COLOR_FILTER_SYSTEM_PROMPT",
    ]
    for name in expected_names:
        val = getattr(prompts_mod, name, None)
        assert isinstance(val, str) and len(val.strip()) > 30, f"Prompt {name} missing or too short"


def test_centralized_llm_models_repository_exports_all_non_empty_models():
    import src.utils.llm_models as models_mod

    expected_names = [
        "DATA_EXTRACTION_CLEANUP_MODEL",
        "DATA_EXTRACTION_JSON_MODEL",
        "BLUEPRINTS_WEB_SEARCH_MODEL",
        "BLUEPRINTS_ENRICH_MODEL",
        "BLUEPRINTS_DB_MATCH_MODEL",
        "BLUEPRINTS_VALIDATE_CLUSTERS_MODEL",
        "BLUEPRINTS_SYNTHESIZE_MODEL",
        "BLUEPRINTS_EQUIVALENCE_ORACLE_MODEL",
        "CODES_DEDUCTION_DEFAULT_MODEL",
        "PHOTO_SEARCH_QUERY_GEN_MODEL",
        "PHOTO_SEARCH_GROUNDED_MODEL",
        "WAREHOUSE_QUERY_PLAN_MODEL",
        "WAREHOUSE_COLOR_FILTER_MODEL",
        "SALES_CHAT_QUERY_PLAN_MODEL",
        "SALES_CHAT_COLOR_FILTER_MODEL",
        "SALES_CHAT_ANSWER_SYNTHESIS_MODEL",
        "BLUEPRINT_REVISION_EXPLANATION_MODEL",
        "DEFAULT_EMBEDDING_MODEL",
    ]
    for name in expected_names:
        val = getattr(models_mod, name, None)
        assert isinstance(val, str) and val.strip(), f"Model constant {name} missing or empty"


@pytest.mark.asyncio
async def test_web_search_blueprints_node_retries_with_barcode_on_not_found():
    state = BlueprintsGraphState(
        new_blueprints=[
            {
                "id": "bp-barcode",
                "is_new": True,
                "cluster_items": [
                    {
                        "vendor_code": "CA138C-01",
                        "barcode": "8058988473066",
                        "article_name": "Borsa Hobo",
                    }
                ],
            }
        ],
        categories={"Borse": {"description": "desc", "sub_categories": {}}},
        brand_name="Caleidos",
    )

    prompts_seen = []

    async def fake_call_with_grounding(*args, **kwargs):
        prompts_seen.append(kwargs["prompt"])
        if len(prompts_seen) == 1:
            return ("<FOUND>false</FOUND><NAME>Caleidos CA138C-01</NAME><DESCRIPTION>Borsa Hobo</DESCRIPTION>", [])
        return ("<FOUND>true</FOUND><NAME>Caleidos Borsa Hobo Pelle</NAME><DESCRIPTION>Borsa hobo ufficiale.</DESCRIPTION>", ["https://example.com/p"])

    with patch("src.agents.article_blueprints_agent.nodes.web_search_blueprints_node.LLMClient") as MockClient:
        mock_inst = MockClient.return_value
        mock_inst.call_with_grounding = AsyncMock(side_effect=fake_call_with_grounding)
        mock_inst.get_logs.return_value = [{"query_usage": 3, "grounding_detected": True}]

        res = await web_search_blueprints_node(state)

    assert len(prompts_seen) == 2
    assert "CA138C-01" in prompts_seen[0]
    assert "8058988473066" not in prompts_seen[0]
    assert "8058988473066" in prompts_seen[1]
    assert "CA138C-01" not in prompts_seen[1]
    assert res["warnings"] == []
    item = res["new_blueprints"][0]["cluster_items"][0]
    assert item["article_name"] == "Caleidos Borsa Hobo Pelle"
    assert item["article_description"] == "Borsa hobo ufficiale."


@pytest.mark.asyncio
async def test_web_search_blueprints_node_no_extra_retry_when_not_found_and_no_barcode():
    state = BlueprintsGraphState(
        new_blueprints=[
            {
                "id": "bp-no-barcode",
                "is_new": True,
                "cluster_items": [
                    {
                        "vendor_code": "UNKNOWN-99",
                        "article_name": "Articolo Ignoto",
                    }
                ],
            }
        ],
        categories={"Borse": {"description": "desc", "sub_categories": {}}},
        brand_name="TestBrand",
    )

    with patch("src.agents.article_blueprints_agent.nodes.web_search_blueprints_node.LLMClient") as MockClient:
        mock_inst = MockClient.return_value
        mock_inst.call_with_grounding = AsyncMock(
            return_value=("<FOUND>false</FOUND><NAME>TestBrand UNKNOWN-99</NAME><DESCRIPTION>Articolo Ignoto</DESCRIPTION>", [])
        )
        mock_inst.get_logs.return_value = [{"query_usage": 3, "grounding_detected": True}]

        res = await web_search_blueprints_node(state)

    mock_inst.call_with_grounding.assert_called_once()
    assert len(res["warnings"]) == 1
    assert res["new_blueprints"][0].get("web_search_unverified") is True


@pytest.mark.asyncio
async def test_oracle_and_induction_evaluates_db_candidates_in_parallel(db_session):
    """
    Verifies that oracle_and_induction_node evaluates all selected DB candidates
    concurrently via asyncio.gather (max_in_flight == 3 for 3 candidates).
    """
    import asyncio
    from src.agents.article_blueprints_agent.nodes import oracle_and_induction_node as oracle_node
    from src.agents.article_blueprints_agent.nodes.model_equivalence_oracle import (
        DIFFERENT_MODEL,
        OracleEvaluationResult,
    )

    cohort = [
        {
            "id": f"db-bp-{idx}",
            "normalized_vendor_code": f"4110470{idx}",
            "article_name": f"Articolo DB {idx}",
            "description": f"Descrizione DB {idx}",
            "embedding": [1.0, 0.0],
        }
        for idx in range(1, 4)
    ]

    state = BlueprintsGraphState(
        new_blueprints=[
            {
                "id": "stg-bp-1",
                "is_new": True,
                "article_name": "Portachiavi Liverpool",
                "description": "Portachiavi multiplo",
                "cluster_items": [
                    {
                        "item_id": "item-1",
                        "vendor_code": "41104783",
                        "article_name": "Portachiavi Liverpool",
                        "colors": ["blunavy"],
                    }
                ],
            }
        ],
        categories={"Portachiavi": {"description": "desc", "sub_categories": {}}},
        brand_id="brand-1",
        brand_name="Roncato",
        brand_cohort=cohort,
    )

    in_flight = 0
    max_in_flight = 0

    async def fake_evaluate_pair(client, cluster, cand):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.05)
            return OracleEvaluationResult(
                verdict=DIFFERENT_MODEL,
                final_score=10.0,
                raw_score=10.0,
                write_negative_constraint=False,
                code_verdict="NEUTRAL",
                color_relation="DIFFERENT",
                dimensions={},
                reasoning="different",
            )
        finally:
            in_flight -= 1

    with patch.object(oracle_node, "LLMClient"), \
         patch.object(oracle_node, "embed_entity", new=AsyncMock(return_value=[1.0, 0.0])), \
         patch.object(oracle_node, "select_candidates", return_value=cohort), \
         patch.object(oracle_node, "evaluate_pair", side_effect=fake_evaluate_pair):
        res = await oracle_node.oracle_and_induction_node(state)

    assert max_in_flight == 3
    assert len(res["new_blueprints"]) == 1





