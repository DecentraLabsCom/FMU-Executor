from io import BytesIO
import xml.etree.ElementTree as ET
import zipfile

import pytest

from app.fmi_ls_experiments import _parse_experiment, read_fmi_ls_ref_experiments
from app.fmi_ls_ref_resources import parse_experiment_parameter_set


def discover(tmp_path, experiments, resources, *, declarations=None):
    path = tmp_path / "experiments.fmu"
    if declarations is None:
        declarations = """
            <Related role="experiment/smoke-test" type="application/x-ma-hs-experiments"
                     source="../../resources/study.exp"/>
        """
    manifest = f"""
        <fmiReferences xmlns:ls="http://fmi-standard.org/fmi-ls-manifest"
                       ls:fmi-ls-name="org.fmi-standard.fmi-ls-ref" ls:fmi-ls-version="1.0">
            {declarations}
        </fmiReferences>
    """
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("extra/org.fmi-standard.fmi-ls-ref/fmi-ls-manifest.xml", manifest)
        archive.writestr("resources/study.exp", experiments)
        for name, contents in resources.items():
            archive.writestr(f"resources/{name}", contents)
    return read_fmi_ls_ref_experiments(path, parse_parameter_set=parse_experiment_parameter_set)


def test_archive_discovery_combines_local_parameters_and_csv_as_one_executable_experiment(tmp_path):
    result = discover(tmp_path, """
        <Experiments xmlns="http://modelica.org/HSExperiments1/HSExperiments"
                     name="Step response" description="Nominal operating point">
            <Annotations/>
            <TransientExperiment name="Unit step" startTime="2" stopTime="3" stepSize="0.25">
                <Parameters source="plant.ssv"/>
                <Stimuli source="changes.csv" type="text/csv; charset=utf-8"/>
            </TransientExperiment>
        </Experiments>
    """, {
        "plant.ssv": """
            <ParameterSet version="2.0" name="Baseline">
                <Parameters><Parameter name="gain"><Real unit="V" value="5"/></Parameter></Parameters>
            </ParameterSet>
        """,
        "changes.csv": "\ufefftime,u,load\r\n2,0,4\r\n\r\n2.25,1,3\r\n",
    })

    assert result["truncated"] is False
    [resource] = result["resourceSets"]
    assert (resource["status"], resource["description"]) == ("ready", "Nominal operating point")
    assert resource["experiments"] == [{
        "name": "Unit step", "description": "",
        "options": {"startTime": 2.0, "stopTime": 3.0, "stepSize": 0.25},
        "parameters": {"gain": 5.0}, "parameterUnits": {"gain": "V"},
        "inputSchedule": [
            {"time": 2.0, "values": {"u": 0.0, "load": 4.0}},
            {"time": 2.25, "values": {"u": 1.0, "load": 3.0}},
        ],
        "status": "ready", "reason": "", "eligibleForSmokeProbe": True,
    }]


def test_unavailable_and_unsupported_resources_keep_their_discovery_status(tmp_path):
    result = discover(tmp_path, '<Experiments name="Empty"/>', {}, declarations="""
        <Related role="experiment" type="application/json" source="../../resources/study.exp"/>
        <Related role="experiment" type="application/x-ma-hs-experiments" source="../../resources/missing.exp"/>
        <Related role="experiment" type="application/x-ma-hs-experiments" source="https://models.example.test/other.exp"/>
        <Related role="experiment" type="application/x-ma-hs-experiments" source="../../resources/study.exp"/>
    """)
    assert [(r["status"], r["reason"]) for r in result["resourceSets"]] == [
        ("unsupported", "unsupported_experiment_media_type"),
        ("unavailable", "experiment_file_missing_or_ambiguous"),
        ("unsupported", "external_or_unsafe_resource"),
        ("invalid", "no_experiments"),
    ]
    assert result["resourceSets"][2]["source"] == ""


@pytest.mark.parametrize("csv", [
    "time,u,u\n0,0,0\n",
    "time,u\n0,0\n0.25,1,2\n",
    "time,u\n0,NaN\n",
    "time,u\n0,0\n0.25,1\n0.25,2\n",
    "time,u\n0,0\n0.2,1\n",
    "time,u\n0.25,1\n",
    "time,u\n0,1\n1,2\n",
])
def test_invalid_stimulus_cannot_be_published_as_a_partial_schedule(tmp_path, csv):
    result = discover(tmp_path, """
        <Experiments name="Study">
            <Experiment name="Step" startTime="0" stopTime="1" stepSize="0.25">
                <Stimuli source="signal.csv"/>
            </Experiment>
        </Experiments>
    """, {"signal.csv": csv})
    [resource] = result["resourceSets"]
    assert resource["status"] == "invalid"
    [case] = resource["experiments"]
    assert (case["status"], case["reason"], case["inputSchedule"]) == ("invalid", "invalid_stimuli_csv", [])


def _parse(xml):
    with zipfile.ZipFile(BytesIO(), "w") as archive:
        return _parse_experiment(
            ET.fromstring(xml),
            experiment_namespace="",
            archive=archive,
            experiment_archive_path="extra/org.fmi-standard.fmi-ls-ref/experiments/demo.exp",
            resource_name_counts={},
            parse_parameter_set=lambda _data: None,
            remaining_parameter_bytes=0,
        )


def test_positive_ma_hs_experiment_tolerance_is_executable():
    case = _parse('<TransientExperiment name="Tight response" tolerance="1e-7"/>')

    assert case["status"] == "ready"
    assert case["options"] == {"tolerance": 1e-7}
    assert case["reason"] == ""


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity", "not-a-number"])
def test_invalid_ma_hs_experiment_tolerance_is_rejected(value):
    case = _parse(f'<TransientExperiment name="Invalid" tolerance="{value}"/>')

    assert case["status"] == "invalid"
    assert case["reason"] in {"invalid_experiment_tolerance", "invalid_experiment_time_option"}
