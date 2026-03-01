from motionstage_blender.models import MappingDefinition, MotionStageRun, TrackSample, parse_component_mask


def test_parse_component_mask_parses_and_normalizes():
    assert parse_component_mask("0, 2,3") == (0, 2, 3)
    assert parse_component_mask("   ") == ()


def test_parse_component_mask_rejects_negative_indices():
    try:
        parse_component_mask("0,-1")
    except ValueError as err:
        assert "must be >= 0" in str(err)
    else:
        raise AssertionError("expected ValueError for negative indices")


def test_motion_stage_run_roundtrip_dict():
    run = MotionStageRun(
        name="take_a",
        mappings=[
            MappingDefinition(
                mapping_id="m1",
                source_output="demo.position",
                source_device="00000000-0000-0000-0000-000000000111",
                target_object_id="00000000-0000-0000-0000-000000000222",
                target_object_name="Camera",
                target_attribute="position",
                component_mask=(0, 1, 2),
            )
        ],
        samples=[
            TrackSample(
                timestamp_ns=1,
                object_name="Camera",
                attribute_name="position",
                value=[1.0, 2.0, 3.0],
            )
        ],
    )

    payload = run.to_dict()
    restored = MotionStageRun.from_dict(payload)

    assert restored.name == run.name
    assert restored.mappings[0].source_device == "00000000-0000-0000-0000-000000000111"
    assert restored.mappings[0].component_mask == (0, 1, 2)
    assert restored.samples[0].value == [1.0, 2.0, 3.0]
