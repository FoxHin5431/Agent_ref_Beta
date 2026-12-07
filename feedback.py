"""Open the Microsoft Forms feedback page from Agent Ref Beta."""

import streamlit as st

_FEEDBACK_URL = (
    "https://forms.cloud.microsoft/Pages/ResponsePage.aspx"
    "?id=VdQuDq-WAEG-06jl_ZgWhUYCqlRkhdVKggSO52XE7RRUNEczTzdDQlJDOUc4OUMzNTUxOFRXTjlXVi4u"
    "&rd0defd46421a48019a064ccbcd1f6a73=%22Agent%20Ref%20Beta%22"
)


def render_feedback():
    st.link_button("Send feedback", _FEEDBACK_URL, use_container_width=True)
