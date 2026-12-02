"""👥 案例與屬性（M7）Streamlit 獨立頁面模組。

介面位置設計理由：
- 作為側邊欄獨立頁面，讓研究者在完成「① 匯入與去識別化」確認後就能立即建立案例分組與屬性，
  不需等到 ② 與 ③ 建立編碼簿後才可填寫，並保持 ①→⑤ 主流程的線性清楚結構。
- ⑤ 分析結果新增「⚖️ 依屬性比較」頁籤專注於跨屬性比較與熱圖／段落檢視。
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from qualcoder.cases import (
    ATTRIBUTE_TYPE_LABELS_ZH,
    CASE_ATTRIBUTES_PRIVACY_REMINDER,
    AttributeDefinition,
    AttributeType,
    CaseAttributesStore,
    assign_documents_to_cases,
    clean_option_list,
    export_attribute_template_csv,
    export_attribute_template_excel,
    is_empty_attr_value,
    load_case_attributes,
    save_case_attributes,
    slugify_attribute_id,
    sync_cases_with_documents,
    validate_and_import_attributes_file,
    validate_attribute_value,
)
from qualcoder.codebook.storage import (
    list_codebook_projects,
    list_deidentified_documents,
    safe_project_slug,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.models import Document


def _available_projects(paths: ProjectPaths) -> list[str]:
    names: list[str] = list(list_codebook_projects(paths))
    if paths.cases_dir.exists():
        for child in sorted(paths.cases_dir.iterdir(), key=lambda p: p.name):
            if child.is_dir() and (child / "attributes.yaml").exists() and child.name not in names:
                names.append(child.name)
    if "default" not in names:
        names.insert(0, "default")
    return names


def _render_attribute_definitions_tab(
    *,
    paths: ProjectPaths,
    store: CaseAttributesStore,
    logger: DecisionLogger,
) -> None:
    st.subheader("1. 定義分析屬性（類別／數值／文字）")
    st.caption(
        "先設定您想比較的背景或來源屬性（例如：家庭背景、年資、職業群組、學校類型）；"
        "設定完成後即可於下個頁籤以表格填寫，或下載 Excel／CSV 範本批次匯入。"
    )

    if store.attributes:
        rows = [
            {
                "屬性名稱": a.name,
                "屬性 ID": a.id,
                "類型": ATTRIBUTE_TYPE_LABELS_ZH.get(a.attr_type, a.attr_type),
                "類別選項": "、".join(a.options) if a.options else "—",
                "說明": a.description,
            }
            for a in store.attributes
        ]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.info("目前尚未定義任何案例屬性，請於下方新增第一個屬性。")

    st.divider()
    c_add, c_edit = st.columns(2)

    with c_add:
        st.markdown("#### ＋ 新增屬性定義")
        new_name = st.text_input(
            "屬性名稱",
            placeholder="例：家庭背景、年資、年齡區間、學校類型",
            key="cases_new_attr_name",
        )
        new_type: AttributeType = st.selectbox(
            "屬性類型",
            options=["categorical", "numeric", "text"],
            format_func=lambda t: ATTRIBUTE_TYPE_LABELS_ZH[t],
            key="cases_new_attr_type",
        )
        new_opts_raw = ""
        if new_type == "categorical":
            new_opts_raw = st.text_area(
                "類別選項（以逗號、頓號或換行分隔，必填）",
                placeholder="例：勞工家庭, 中產家庭, 專業管理家庭",
                height=80,
                key="cases_new_attr_opts",
            )
        new_desc = st.text_input(
            "屬性說明（選填）",
            placeholder="例：依父母主要職業分類，採粗分類避免識別身分",
            key="cases_new_attr_desc",
        )
        if st.button("新增屬性定義", type="primary", key="cases_add_attr_btn"):
            try:
                base_id = slugify_attribute_id(new_name, fallback="attr")
                existing_ids = {a.id for a in store.attributes}
                attr_id = base_id
                suffix = 2
                while attr_id in existing_ids:
                    attr_id = f"{base_id}_{suffix}"
                    suffix += 1
                attr_def = AttributeDefinition(
                    id=attr_id,
                    name=new_name.strip(),
                    attr_type=new_type,
                    options=clean_option_list(new_opts_raw) if new_type == "categorical" else [],
                    description=new_desc.strip(),
                )
                updated = CaseAttributesStore.model_validate(
                    store.model_copy(update={"attributes": [*store.attributes, attr_def]}).model_dump()
                )
                save_case_attributes(updated, paths)
                logger.log_attribute_definition_changed(
                    project_name=updated.project_name,
                    change_kind="created",
                    attribute_id=attr_def.id,
                    attribute_name=attr_def.name,
                    attr_type=attr_def.attr_type,
                    option_count=len(attr_def.options),
                )
                st.success(f"已新增屬性「{attr_def.name}」並寫入決策紀錄！")
                st.rerun()
            except Exception as exc:
                st.error(f"新增屬性失敗：{exc}")

    with c_edit:
        st.markdown("#### ✏️ 修改或刪除既有屬性")
        if not store.attributes:
            st.caption("（新增屬性後即可在此修改選項或說明。）")
        else:
            attr_ids = [a.id for a in store.attributes]
            attr_map = {a.id: a for a in store.attributes}
            sel_id = st.selectbox(
                "選擇要修改的屬性",
                options=attr_ids,
                format_func=lambda aid: f"{attr_map[aid].name} ({attr_map[aid].attr_type})",
                key="cases_edit_attr_select",
            )
            cur = attr_map[sel_id]
            edit_name = st.text_input("修改屬性名稱", value=cur.name, key=f"cases_edit_name_{cur.id}")
            edit_opts_raw = ""
            if cur.attr_type == "categorical":
                edit_opts_raw = st.text_area(
                    "類別選項（逗號、頓號或換行分隔）",
                    value=", ".join(cur.options),
                    height=80,
                    key=f"cases_edit_opts_{cur.id}",
                )
            edit_desc = st.text_input("屬性說明", value=cur.description, key=f"cases_edit_desc_{cur.id}")

            b1, b2 = st.columns(2)
            if b1.button("儲存屬性修改", type="primary", key=f"cases_save_attr_btn_{cur.id}"):
                try:
                    new_attr = AttributeDefinition(
                        id=cur.id,
                        name=edit_name.strip(),
                        attr_type=cur.attr_type,
                        options=clean_option_list(edit_opts_raw) if cur.attr_type == "categorical" else [],
                        description=edit_desc.strip(),
                    )
                    new_attrs = [new_attr if a.id == cur.id else a for a in store.attributes]
                    # 若屬性改名，同步搬移既有案例中的鍵名
                    new_cases = list(store.cases)
                    if new_attr.name != cur.name:
                        remapped_cases = []
                        for c in new_cases:
                            attrs_copy = dict(c.attributes)
                            if cur.name in attrs_copy:
                                attrs_copy[new_attr.name] = attrs_copy.pop(cur.name)
                            remapped_cases.append(c.model_copy(update={"attributes": attrs_copy}))
                        new_cases = remapped_cases
                    updated = CaseAttributesStore.model_validate(
                        store.model_copy(update={"attributes": new_attrs, "cases": new_cases}).model_dump()
                    )
                    save_case_attributes(updated, paths)
                    logger.log_attribute_definition_changed(
                        project_name=updated.project_name,
                        change_kind="updated",
                        attribute_id=new_attr.id,
                        attribute_name=new_attr.name,
                        attr_type=new_attr.attr_type,
                        option_count=len(new_attr.options),
                    )
                    st.success(f"已更新屬性「{new_attr.name}」！")
                    st.rerun()
                except Exception as exc:
                    st.error(f"修改屬性失敗：{exc}")

            if b2.button("刪除此屬性", key=f"cases_del_attr_btn_{cur.id}"):
                remaining_attrs = [a for a in store.attributes if a.id != cur.id]
                cleaned_cases = []
                for c in store.cases:
                    attrs_copy = {k: v for k, v in c.attributes.items() if k not in (cur.name, cur.id)}
                    cleaned_cases.append(c.model_copy(update={"attributes": attrs_copy}))
                updated = store.model_copy(update={"attributes": remaining_attrs, "cases": cleaned_cases})
                save_case_attributes(updated, paths)
                logger.log_attribute_definition_changed(
                    project_name=updated.project_name,
                    change_kind="deleted",
                    attribute_id=cur.id,
                    attribute_name=cur.name,
                    attr_type=cur.attr_type,
                    option_count=len(cur.options),
                )
                st.success(f"已刪除屬性「{cur.name}」。")
                st.rerun()


def _render_cases_table_editor_tab(
    *,
    paths: ProjectPaths,
    store: CaseAttributesStore,
    documents: list[Document],
    logger: DecisionLogger,
) -> None:
    synced = sync_cases_with_documents(store, documents)
    proj_slug = safe_project_slug(synced.project_name)

    st.subheader("2A. 文件與案例歸併設定（多份文件可歸為同一案例）")
    st.caption(
        "預設每份去識別化文件對應 1 個案例；若同一受訪者有多次訪談（例如 `p01_visit1` 與 `p01_visit2`），"
        "只要將多份文件填入相同的「所屬案例 ID」，系統就會自動合併為同一個案例，比較時不會重複計算人數。"
    )

    doc_to_case = {did: c for c in synced.cases for did in c.document_ids}
    mapping_rows = [
        {
            "文件 ID": doc.document_id,
            "文件標題": doc.title or doc.document_id,
            "所屬案例 ID": doc_to_case[doc.document_id].case_id if doc.document_id in doc_to_case else doc.document_id,
            "案例名稱": doc_to_case[doc.document_id].name if doc.document_id in doc_to_case else (doc.title or doc.document_id),
        }
        for doc in documents
    ]
    edited_map_df = st.data_editor(
        pd.DataFrame(mapping_rows),
        hide_index=True,
        disabled=["文件 ID", "文件標題"],
        width="stretch",
        key=f"cases_doc_mapping_editor_{proj_slug}",
    )
    if st.button("儲存案例分組設定", key=f"cases_save_mapping_btn_{proj_slug}"):
        assignments: list[tuple[str, str, str]] = []
        for row in edited_map_df.to_dict(orient="records"):
            did = str(row["文件 ID"]).strip()
            raw_cid = row.get("所屬案例 ID")
            raw_cname = row.get("案例名稱")
            cid = did if is_empty_attr_value(raw_cid) else str(raw_cid).strip()
            cname = cid if is_empty_attr_value(raw_cname) else str(raw_cname).strip()
            assignments.append((did, cid, cname))
        updated = assign_documents_to_cases(synced, assignments)
        save_case_attributes(updated, paths)
        logger.log_case_mapping_updated(
            project_name=updated.project_name,
            case_count=len(updated.cases),
            document_count=len(documents),
        )
        st.success(f"已更新案例分組：目前共 {len(updated.cases)} 個案例（涵蓋 {len(documents)} 份文件）。")
        st.rerun()

    st.divider()
    st.subheader("2B. 案例屬性值表格編輯")
    if not synced.attributes:
        st.info("請先在「🏷️ 屬性定義管理」建立至少一個屬性，即可在此表格直接填寫每個案例的屬性值。")
        return

    val_rows: list[dict[str, Any]] = []
    for c in synced.cases:
        row: dict[str, Any] = {
            "案例 ID": c.case_id,
            "案例名稱": c.name,
            "包含文件數": len(c.document_ids),
            "包含文件 ID": ", ".join(c.document_ids),
        }
        for attr in synced.attributes:
            val = c.attributes.get(attr.name)
            if val is None and attr.id in c.attributes:
                val = c.attributes.get(attr.id)
            if attr.attr_type == "numeric":
                row[attr.name] = None if is_empty_attr_value(val) else float(val)
            else:
                row[attr.name] = "" if is_empty_attr_value(val) else str(val)
        val_rows.append(row)

    col_config: dict[str, Any] = {}
    for attr in synced.attributes:
        if attr.attr_type == "categorical":
            col_config[attr.name] = st.column_config.SelectboxColumn(
                attr.name,
                help=attr.description or None,
                options=["", *attr.options],
                required=False,
            )
        elif attr.attr_type == "numeric":
            col_config[attr.name] = st.column_config.NumberColumn(
                attr.name,
                help=attr.description or None,
            )
        else:
            col_config[attr.name] = st.column_config.TextColumn(
                attr.name,
                help=attr.description or None,
            )

    edited_vals_df = st.data_editor(
        pd.DataFrame(val_rows),
        hide_index=True,
        disabled=["案例 ID", "包含文件數", "包含文件 ID"],
        column_config=col_config,
        width="stretch",
        key=f"cases_attr_values_editor_{proj_slug}_{len(synced.attributes)}_{len(synced.cases)}",
    )

    if st.button("💾 儲存案例屬性值", type="primary", key=f"cases_save_values_btn_{proj_slug}"):
        cases_by_id = {c.case_id: c for c in synced.cases}
        val_errors: list[str] = []
        new_cases = []
        for idx, row in enumerate(edited_vals_df.to_dict(orient="records"), start=1):
            cid = str(row["案例 ID"]).strip()
            orig_case = cases_by_id[cid]
            raw_name = row.get("案例名稱")
            cname = orig_case.name if is_empty_attr_value(raw_name) else str(raw_name).strip()
            new_attrs: dict[str, Any] = {}
            for attr in synced.attributes:
                raw_v = row.get(attr.name)
                norm_v, err = validate_attribute_value(attr, raw_v)
                if err is not None:
                    val_errors.append(f"第 {idx} 列（案例「{cid}」）：{err}")
                else:
                    new_attrs[attr.name] = norm_v
            new_cases.append(orig_case.model_copy(update={"name": cname, "attributes": new_attrs}))

        if val_errors:
            st.error("儲存失敗，請修正以下錯誤：\n" + "\n".join(f"- {e}" for e in val_errors))
        else:
            updated = synced.model_copy(update={"cases": new_cases})
            save_case_attributes(updated, paths)
            logger.log_case_attributes_imported(
                project_name=updated.project_name,
                source_format="table",
                case_count=len(new_cases),
                attribute_names=[a.name for a in updated.attributes],
                merged_case_count=sum(1 for c in new_cases if len(c.document_ids) > 1),
            )
            st.success("已儲存所有案例屬性值並寫入決策紀錄（決策紀錄不含任何個案屬性值）！")
            st.rerun()


def _render_template_import_tab(
    *,
    paths: ProjectPaths,
    store: CaseAttributesStore,
    documents: list[Document],
    logger: DecisionLogger,
) -> None:
    st.subheader("3. 下載屬性範本（Excel／CSV）與驗證匯入")
    st.caption(
        "若案例較多，建議先下載範本檔於本機 Excel 填寫，再上傳匯入。系統會逐列檢查欄位、型別、類別選項與未知案例，有任何錯誤會逐列說明且不寫入。"
    )

    slug = safe_project_slug(store.project_name)
    d1, d2 = st.columns(2)
    d1.download_button(
        "下載屬性填寫範本 (Excel .xlsx)",
        data=export_attribute_template_excel(store, documents),
        file_name=f"{slug}_case_attributes_template.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"cases_dl_tpl_xlsx_{slug}",
    )
    d2.download_button(
        "下載屬性填寫範本 (CSV .csv)",
        data=export_attribute_template_csv(store, documents),
        file_name=f"{slug}_case_attributes_template.csv",
        mime="text/csv; charset=utf-8",
        key=f"cases_dl_tpl_csv_{slug}",
    )

    st.divider()
    uploaded = st.file_uploader(
        "上傳填寫完成的屬性檔（.xlsx 或 .csv）",
        type=["xlsx", "csv"],
        key=f"cases_import_uploader_{slug}",
    )
    if uploaded is not None:
        preview_res = validate_and_import_attributes_file(
            uploaded.getvalue(),
            uploaded.name,
            store,
            documents,
            allow_empty=True,
            save=False,
        )
        if preview_res.errors:
            st.error(f"驗證未通過（共 {len(preview_res.errors)} 筆錯誤），尚未寫入任何資料，請修正後重新上傳：")
            for err in preview_res.errors:
                st.markdown(f"- ❌ {err.message}")
        else:
            st.success(
                f"驗證通過！將更新 **{preview_res.updated_case_count}** 個案例"
                + (
                    f"（其中 {preview_res.merged_case_count} 個為多文件合併案例）"
                    if preview_res.merged_case_count
                    else ""
                )
                + "。"
            )
            if preview_res.warnings:
                with st.expander(f"空值提醒（共 {len(preview_res.warnings)} 筆，比較時將歸類為「未填寫」）", expanded=False):
                    for w in preview_res.warnings:
                        st.markdown(f"- ℹ {w.message}")

            if st.button("確認匯入並儲存案例屬性", type="primary", key=f"cases_confirm_import_btn_{slug}"):
                final_res = validate_and_import_attributes_file(
                    uploaded.getvalue(),
                    uploaded.name,
                    store,
                    documents,
                    allow_empty=True,
                    paths=paths,
                    logger=logger,
                    save=True,
                )
                if final_res.ok:
                    st.success("已匯入案例屬性並寫入決策紀錄（不含個案屬性值）！")
                    st.rerun()
                else:
                    st.error("匯入失敗，請檢查檔案內容。")


def render_cases_page(paths: ProjectPaths) -> None:
    """渲染側邊欄「👥 案例與屬性」頁面（① 確認去識別化文件後即可使用）。"""
    st.title("👥 案例與屬性")
    st.caption(
        "為每位受訪者／文件（或合併多次訪談的案例）加上分析所需屬性，供 ⑤「依屬性比較」使用；"
        "資料僅存於本機 `data/cases/<專案>/attributes.yaml`。"
    )
    st.warning(CASE_ATTRIBUTES_PRIVACY_REMINDER)

    logger = DecisionLogger(paths.decision_log_path)
    deid_pairs = list_deidentified_documents(paths.processed_dir)
    documents = [doc for _p, doc in deid_pairs]

    projects = _available_projects(paths)
    project_name = st.selectbox(
        "選擇專案",
        options=projects,
        index=0,
        key="cases_project_select",
    )

    try:
        store = load_case_attributes(paths, project_name)
    except Exception as exc:
        st.error(f"讀取案例屬性設定失敗：{exc}")
        return

    if not documents:
        st.info(
            "目前尚未偵測到 ① 確認後的去識別化文件（`data/processed/` 為空）。"
            "您可以先在下方「屬性定義管理」預先建立分析屬性；待完成「① 匯入與去識別化」確認後，即可填寫或匯入各案例的屬性值。"
        )
        _render_attribute_definitions_tab(paths=paths, store=store, logger=logger)
        return

    synced = sync_cases_with_documents(store, documents)
    m1, m2, m3 = st.columns(3)
    m1.metric("已去識別化文件數", len(documents))
    m2.metric("目前案例數", len(synced.cases))
    m3.metric("已定義屬性數", len(synced.attributes))

    tab_defs, tab_edit, tab_import = st.tabs(
        ["🏷️ 屬性定義管理", "👥 案例分組與表格編輯", "📥 Excel／CSV 範本與匯入"]
    )
    with tab_defs:
        _render_attribute_definitions_tab(paths=paths, store=synced, logger=logger)
    with tab_edit:
        _render_cases_table_editor_tab(paths=paths, store=synced, documents=documents, logger=logger)
    with tab_import:
        _render_template_import_tab(paths=paths, store=synced, documents=documents, logger=logger)
