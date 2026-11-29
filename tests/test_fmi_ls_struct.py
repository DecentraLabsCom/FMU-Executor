import zipfile

import pytest

from app.fmi_ls_struct import MANIFEST_NAME, MANIFEST_PATH, TERMINALS_PATH, read_fmi_ls_struct


MANIFEST = f"""
<fmiLayeredStandardManifest xmlns:ls="http://fmi-standard.org/fmi-ls-manifest"
    ls:fmi-ls-name="{MANIFEST_NAME}" ls:fmi-ls-version="1.0"/>
"""


def terminal(name, members, kind="rectilinearGrid"):
    return f"""
        <Terminal name="{name}" terminalKind="{MANIFEST_NAME}.map.{kind}"
                  matchingRule="{MANIFEST_NAME}.map">{members}</Terminal>
    """


def member(name, kind, children=""):
    return f"""
        <TerminalMemberVariable variableName="{name}" memberName="{name}"
                                variableKind="{MANIFEST_NAME}.map.{kind}">
            {children}
        </TerminalMemberVariable>
    """


def write_struct_archive(path, terminals, manifest=MANIFEST):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(MANIFEST_PATH, manifest)
        archive.writestr(TERMINALS_PATH, terminals)
    return path


def document(*terminals):
    return (
        '<fmiTerminalsAndIcons fmiVersion="3.0"><Terminals>'
        + "".join(terminals) + "</Terminals></fmiTerminalsAndIcons>"
    )


def test_struct_reads_map_bindings_from_archive_and_skips_malformed_siblings(tmp_path):
    ordering = f'<Annotation type="{MANIFEST_NAME}.orderingConstraint"> strictlyIncreasing </Annotation>'
    ordered_axis = member("speed", "domain", f"<Annotations>{ordering}</Annotations>")
    duplicate_ordering = member("speed", "domain", f"<Annotations>{ordering}{ordering}</Annotations>")
    output = member("torque", "codomain")
    path = write_struct_archive(tmp_path / "model.fmu", document(
        terminal("missing output", ordered_axis),
        terminal("ambiguous ordering", duplicate_ordering + output),
        terminal("undeclared variable", ordered_axis + member("hidden", "codomain")),
        terminal("wrong order", output + ordered_axis),
        terminal("curve", ordered_axis + member("command", "domainInput") + output
                 + member("observedTorque", "codomainOutput")),
    ))

    result = read_fmi_ls_struct(
        path, fmi_version="3.0", variable_names=["speed", "command", "torque", "observedTorque"],
    )
    assert result["manifestVersion"] == "1.0"
    [curve] = result["maps"]
    assert curve["name"] == "curve"
    assert curve["members"] == [
        {"variableName": "speed", "memberName": "speed", "variableKind": MANIFEST_NAME + ".map.domain",
         "orderingConstraint": "strictlyIncreasing"},
        {"variableName": "command", "memberName": "command", "variableKind": MANIFEST_NAME + ".map.domainInput"},
        {"variableName": "torque", "memberName": "torque", "variableKind": MANIFEST_NAME + ".map.codomain"},
        {"variableName": "observedTorque", "memberName": "observedTorque",
         "variableKind": MANIFEST_NAME + ".map.codomainOutput"},
    ]


@pytest.mark.parametrize(("fmi_version", "terminals"), [
    ("2.0", document()),
    ("3.0", "<unexpected />"),
    ("3.0", "<fmiTerminalsAndIcons>"),
    ("3.0", '<fmiTerminalsAndIcons fmiVersion="2.0"/>'),
])
def test_struct_ignores_metadata_with_an_incompatible_version_or_unreadable_document(
    tmp_path, fmi_version, terminals,
):
    path = write_struct_archive(tmp_path / "model.fmu", terminals)
    assert read_fmi_ls_struct(path, fmi_version=fmi_version) is None
