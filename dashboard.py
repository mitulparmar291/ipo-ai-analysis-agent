import os
import streamlit as st
from agent import run_agent, cleanup_old_reports, REPORTS_DIR, safe_int

st.set_page_config(page_title="IPO AI Analysis Agent", layout="wide")
st.title("IPO AI Analysis Agent")
st.caption("Running Open IPOs Compare & Best Pick Spotlight | 7-Day Auto-Cleanup Active")

# Startup par 7 divas thi juni files clean karo
cleanup_old_reports(REPORTS_DIR, days=7)

# Sidebar: Tamara Custom Parameters
st.sidebar.header("Tamara Analysis Parameters")

ipo_type = st.sidebar.selectbox(
    "IPO Category",
    ["All (Mainboard + SME)", "Mainboard Only", "SME Only"],
    index=0,
)
min_gmp = st.sidebar.slider("Minimum GMP (%)", 0, 100, 20)
min_total_sub = st.sidebar.number_input("Minimum Total Subscription (x)", min_value=0.0, value=2.0, step=0.5)
min_qib_sub = st.sidebar.number_input("Minimum QIB Subscription (x)", min_value=0.0, value=1.0, step=0.5)
prefer_fresh = st.sidebar.checkbox("Fresh Issue ne OFS karta vadhare preference aapo", value=True)
extra_rule = st.sidebar.text_area(
    "Extra Rules (Optional)",
    placeholder="Jem ke: High debt companies skip karo, P/E reasonable hovu joiye",
)

user_params = {
    "ipo_type": ipo_type,
    "min_gmp": min_gmp,
    "min_total_sub": min_total_sub,
    "min_qib_sub": min_qib_sub,
    "prefer_fresh": prefer_fresh,
    "extra_rule": extra_rule.strip(),
}

# Run Button
if st.button("Running Open IPOs Compare & Best IPO Shodho", type="primary"):
    with st.spinner("Hal na badha Running Open IPOs fetch, parameter-match ane compare thai rahya che..."):
        result_data, md_report, saved_path = run_agent(user_params)

    if not result_data:
        st.error("Open IPO data fetch karva ma error aavi. Terminal logs check karo.")
    elif result_data.get("empty_filter"):
        st.warning(f"Hal ma **{result_data['filter_name']}** category ma koi running open IPO nathi. Category 'All' kari ne try karo.")
    else:
        st.success(f"Comparison ready che ane report save thai gayi: {saved_path}")

        # 1. ALAG HIGHLIGHTED SPOTLIGHT CARD: BEST RUNNING IPO
        best = result_data.get("best_ipo")
        if best:
            st.subheader("Top Selected Running IPO (Tamara Parameters Mujab)")
            with st.container(border=True):
                match_status = best.get("match_status", "Partial Match")
                badge_color = "green" if "full" in match_status.lower() else "orange"

                st.markdown(
                    f"### {best.get('company_name', 'Top IPO')}  "
                    f":{badge_color}-badge[{match_status}]  "
                    f":blue-badge[{best.get('ipo_type', 'IPO')}]  "
                    f":violet-badge[{best.get('matched_parameters_summary', '')}]"
                )
                st.caption(
                    f"Price Band: {best.get('price_band', '-')}  |  "
                    f"Issue Size: {best.get('issue_size', '-')}  |  "
                    f"Dates: {best.get('dates', '-')}"
                )

                safe_score = safe_int(best.get("safe_pct"), 50)
                risk_score = 100 - safe_score

                c1, c2, c3, c4 = st.columns(4)
                c1.metric("Live GMP", best.get("live_gmp", "Unavailable"))
                c2.metric("Safe / Strength Score", f"{safe_score}%")
                c3.metric("Risk / Unsafe Score", f"{risk_score}%")
                c4.metric("Match Status", match_status)

                st.progress(
                    safe_score / 100,
                    text=f"Estimated Safety Meter: {safe_score}% Safe vs {risk_score}% Risk (Rule-Based Estimate)",
                )

                st.markdown(f"**Live Subscription:** {best.get('live_subscription', '-')}")
                st.divider()

                left_col, right_col = st.columns(2)
                with left_col:
                    st.markdown("**Parameter Match Checklist**")
                    for chk in best.get("parameter_checks", []):
                        status = str(chk.get("status", "N/A")).upper()
                        icon = "✅" if status == "PASS" else "❌" if status == "FAIL" else "➖"
                        st.markdown(f"{icon} **{chk.get('parameter')}** — `{status}` ({chk.get('detail')})")

                with right_col:
                    st.markdown("**Kem Bija Running IPOs Karta Best Che?**")
                    for reason in best.get("why_best", []):
                        st.markdown(f"- {reason}")

                    if best.get("major_risks"):
                        st.markdown("**Dhyan Rakhva Jeva Major Risks:**")
                        for risk in best.get("major_risks", []):
                            st.markdown(f"- {risk}")

        # 2. ALL RUNNING OPEN IPOS HEAD-TO-HEAD COMPARISON TABLE
        comp_table = result_data.get("comparison_table")
        if comp_table:
            st.subheader("Badha Running Open IPOs Nu Head-to-Head Comparison")
            st.dataframe(comp_table, use_container_width=True, hide_index=True)

        # 3. DETAILED FUNDAMENTAL & VALUATION ANALYSIS
        if result_data.get("detailed_analysis_md"):
            st.subheader("Detailed Fundamental & Valuation Analysis")
            st.markdown(result_data["detailed_analysis_md"])

        if result_data.get("disclaimer"):
            st.info(result_data["disclaimer"])

# Sidebar: Last 7 Days Saved Reports
st.sidebar.divider()
st.sidebar.header("Last 7 Days Reports")

if os.path.exists(REPORTS_DIR):
    files = sorted(
        [f for f in os.listdir(REPORTS_DIR) if f.endswith(".md")],
        reverse=True,
    )
    if files:
        selected_file = st.sidebar.selectbox("Juni report vachva mate select karo:", files)
        if st.sidebar.button("Selected Report Kholo"):
            with open(os.path.join(REPORTS_DIR, selected_file), "r", encoding="utf-8") as f:
                st.subheader(f"Saved Report: {selected_file}")
                st.markdown(f.read())
    else:
        st.sidebar.info("Haju koi report save nathi thai.")
else:
    st.sidebar.info("Haju koi report save nathi thai.")