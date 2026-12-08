import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import app.drawing_analyzer as da
from app.drawing_analyzer import (
    DEMO_BLUEPRINTS,
    DrawingAnalyzeRequest,
    DrawingFeature,
    DrawingSpec,
    analyze_uploaded_drawing,
    parse_drawing_annotations,
    recommend_tooling_for_blueprint,
)
from app.repository import ToolingRepository


def test_stress_1_hardened_x12mf_no_fake_d54_and_cbn_internal_bore():
    repo = ToolingRepository(db_url="")
    tt = "Втулка Х12МФ 54-56 HRC, без СОЖ, наруж. Ø50, внутр. диаметр Ø28"
    spec = parse_drawing_annotations(tt, part_name="Втулка Х12МФ")
    assert spec.iso_group == "H"
    assert spec.hardness_hrc == 55.0
    assert not any(f.diameter_mm == 54.0 for f in spec.features)

    ext_feats = [f for f in spec.features if f.kind == "EXTERNAL_ROUGH"]
    bore_feats = [f for f in spec.features if f.kind == "INTERNAL_BORE"]
    assert len(ext_feats) == 1 and ext_feats[0].diameter_mm == 50.0
    assert len(bore_feats) == 1 and bore_feats[0].diameter_mm == 28.0

    plan = recommend_tooling_for_blueprint(repo, spec)
    assert not any("CNMG 190612-GR" in w for w in plan.warnings)

    bore_lines = [ln for ln in plan.kit_lines if ln.feature_id == bore_feats[0].id]
    assert len(bore_lines) == 1
    assert bore_lines[0].iso_code == "CNGA 120408-HT"
    assert bore_lines[0].holder_code != "PDJNR 2525M 15"
    assert all(ln.iso_code != "DNMG 150604-CF" for ln in plan.kit_lines)


def test_stress_2_eskd_left_right_context_bushing_30_12():
    repo = ToolingRepository(db_url="")
    tt = "Втулка 40Х, наруж. Ø30, внутр. диаметр Ø12 глуб. 25"
    spec = parse_drawing_annotations(tt, part_name="Втулка 40Х")

    ext_feats = [f for f in spec.features if f.kind == "EXTERNAL_ROUGH"]
    bore_feats = [f for f in spec.features if f.kind == "INTERNAL_BORE"]
    drill_feats = [f for f in spec.features if f.kind == "HOLE_DRILL"]

    assert len(ext_feats) == 1 and ext_feats[0].diameter_mm == 30.0
    assert len(bore_feats) == 1
    assert bore_feats[0].diameter_mm == 12.0
    assert bore_feats[0].length_or_depth_mm == 25.0
    assert drill_feats == []

    plan = recommend_tooling_for_blueprint(repo, spec)
    ext_line = next(ln for ln in plan.kit_lines if ln.feature_id == ext_feats[0].id)
    bore_line = next(ln for ln in plan.kit_lines if ln.feature_id == bore_feats[0].id)
    assert ext_line.holder_category == "TURNING_EXTERNAL"
    assert bore_line.holder_category == "BORING_BAR"


def test_stress_3_shoulder_pocket_90deg_and_aluminum_turning_holder():
    repo = ToolingRepository(db_url="")

    # 3a. Steel pocket/shoulder 90° must never pick 45° ONMU 0605ANSN
    spec_p = parse_drawing_annotations("Корпус Ст45, фрезерование уступа и кармана 90°", part_name="Корпус")
    plan_p = recommend_tooling_for_blueprint(repo, spec_p)
    sp_lines_p = [
        ln for ln in plan_p.kit_lines
        if any(f.id == ln.feature_id and f.kind == "SHOULDER_POCKET" for f in spec_p.features)
    ]
    assert len(sp_lines_p) == 1
    assert sp_lines_p[0].iso_code in ("APMT 1604PDER-M2", "LNHX 11T408AFN", "WNMU 060610-SN")
    assert sp_lines_p[0].iso_code != "ONMU 0605ANSN"
    assert sp_lines_p[0].holder_category == "SHOULDER_MILL"

    # 3b. Aluminum external turning + 90° shoulder pocket
    spec_n = parse_drawing_annotations(
        "Деталь Д16Т, наруж. Ø40, чистовая Ra 0.8, фрезерование кармана и уступа",
        part_name="Корпус Д16Т",
    )
    plan_n = recommend_tooling_for_blueprint(repo, spec_n)
    ext_lines_n = [
        ln for ln in plan_n.kit_lines
        if any(f.id == ln.feature_id and f.kind in ("EXTERNAL_ROUGH", "EXTERNAL_FINISH") for f in spec_n.features)
    ]
    assert ext_lines_n
    for ln in ext_lines_n:
        assert ln.iso_code == "DCMT 11T304-AL"
        assert ln.holder_category != "BORING_BAR"
        assert ln.holder_category == "TURNING_EXTERNAL"

    sp_lines_n = [
        ln for ln in plan_n.kit_lines
        if any(f.id == ln.feature_id and f.kind == "SHOULDER_POCKET" for f in spec_n.features)
    ]
    assert len(sp_lines_n) == 1
    assert sp_lines_n[0].iso_code == "APMT 1604PDER-AL"
    assert sp_lines_n[0].holder_category == "SHOULDER_MILL"


def test_stress_4_brass_pipe_threads_g34_and_npt12():
    repo = ToolingRepository(db_url="")
    tt = "Штуцер латунь ЛС59-1, наружная резьба G3/4, внутренняя резьба NPT 1/2, внутр. резьба G1/4"
    spec = parse_drawing_annotations(tt, part_name="Штуцер латунный")
    assert spec.iso_group == "N"

    ext_thr = [f for f in spec.features if f.kind == "THREAD_EXTERNAL"]
    int_thr = [f for f in spec.features if f.kind == "THREAD_INTERNAL"]
    assert any(f.thread_code == "G3/4" for f in ext_thr)
    assert any(f.thread_code == "NPT 1/2" for f in int_thr)
    assert any(f.thread_code == "G1/4" for f in int_thr)

    plan = recommend_tooling_for_blueprint(repo, spec)
    ext_line = next(ln for ln in plan.kit_lines if "G3/4" in ln.operation_title)
    assert "16ER" in ext_line.iso_code or "16IR" in ext_line.iso_code or "AG60" in ext_line.iso_code
    assert ext_line.iso_code != "CMTPR 100FN"
    assert "55°" in ext_line.rationale

    for ln in plan.kit_lines:
        if "NPT 1/2" in ln.operation_title or "G1/4" in ln.operation_title:
            assert ln.iso_code != "FORM-M8-HT"
            assert ln.iso_code in ("TM-M16-HT", "TAP-M12-BL-HT")


def test_stress_5_and_6_m4_m6_drills_h7_groove_and_cnc73_attachment(monkeypatch):
    repo = ToolingRepository(db_url="")
    tt = "Корпус Ст45, 4 отв. M4, 4 отв. M6, 2 отв. Ø3.5, 2 отв. Ø5, 2 отв. Ø14 H7, канавка 5 мм"
    spec = parse_drawing_annotations(tt, part_name="Плита распределительная")

    thr_codes = {f.thread_code for f in spec.features if f.kind == "THREAD_INTERNAL"}
    drill_diams = {f.diameter_mm for f in spec.features if f.kind == "HOLE_DRILL"}
    prec_holes = [(f.diameter_mm, f.tolerance) for f in spec.features if f.kind == "HOLE_PRECISION"]
    grooves = [f.width_mm for f in spec.features if f.kind == "GROOVE_PARTING"]

    assert {"M4", "M6"}.issubset(thr_codes)
    assert {3.5, 5.0}.issubset(drill_diams)
    assert (14.0, "H7") in prec_holes
    assert 5.0 in grooves

    def fake_find_cnc73(kind, diameter_mm=None, width_mm=None, thread_code=None, iso_group="P", hole_type="BLIND", db_path=None):
        return {
            "external_id": f"mock-{kind}-{thread_code or diameter_mm or width_mm}",
            "sku": f"CNC73-{kind[:4]}-{thread_code or diameter_mm or width_mm}",
            "name": f"Инструмент cnc73 ({kind})",
            "category_slug": "mock",
            "category_name": "Mock",
            "price_rub": 1250.0,
            "stock_qty": 7,
            "in_stock": True,
            "availability_text": "В наличии: 7",
            "url": "https://cnc73.ru/catalog/mock/item/",
            "image_url": "",
        }

    monkeypatch.setattr(da, "find_best_cnc73_tool", fake_find_cnc73)
    plan = recommend_tooling_for_blueprint(repo, spec)

    assert len(plan.kit_lines) >= 6
    assert any(ln.pre_drill_note and "3.30" in ln.pre_drill_note for ln in plan.kit_lines)
    assert any(ln.pre_drill_note and "5.00" in ln.pre_drill_note for ln in plan.kit_lines)
    assert any(ln.pre_drill_note and "13.80" in ln.pre_drill_note for ln in plan.kit_lines)

    for ln in plan.kit_lines:
        feat = next(f for f in spec.features if f.id == ln.feature_id)
        if feat.kind in ("HOLE_DRILL", "THREAD_INTERNAL", "THREAD_EXTERNAL", "HOLE_PRECISION", "GROOVE_PARTING", "SHOULDER_POCKET"):
            assert ln.cnc73_sku is not None
            assert ln.cnc73_price_rub == 1250.0
            assert ln.cnc73_stock_qty == 7
            assert ln.cnc73_url == "https://cnc73.ru/catalog/mock/item/"
            assert "cnc73.ru:" in ln.rationale


def test_demo_blueprints_all_valid_after_fixes():
    repo = ToolingRepository(db_url="")
    for demo in DEMO_BLUEPRINTS:
        resp = analyze_uploaded_drawing(
            repo,
            DrawingAnalyzeRequest(
                filename=demo["filename"],
                notes_text=demo["notes_text"],
                batch_qty=50,
            ),
        )
        assert resp.plan.total_operations >= 3
        assert len(resp.plan.kit_lines) == resp.plan.total_operations
        assert resp.plan.grand_total_rub > 0
        if demo["id"] == "demo-bushing-h1":
            assert not any(f.diameter_mm == 52.0 or f.diameter_mm == 54.0 for f in resp.plan.spec.features)
            assert not any("CNMG 190612-GR" in w for w in resp.plan.warnings)
