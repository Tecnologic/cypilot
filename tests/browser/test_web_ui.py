# SPDX-License-Identifier: Apache-2.0
"""The web UI in headless Chromium against demo devices: nodes, registers, control, stops, plots, phone."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from web_support import WebServer

pytestmark = pytest.mark.browser

DRIVE = 10
PHONE = {"width": 390, "height": 844}


@pytest.fixture
def server(dsdl: Path) -> Iterator[WebServer]:
    with WebServer() as web:
        web.post("/api/connect", {"demo_devices": 2})
        yield web


@pytest.fixture
def page(browser: Any, server: WebServer) -> Iterator[Any]:
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(server.url)
    page.wait_for_selector(f"[data-node='{DRIVE}']")
    yield page
    context.close()
    assert not errors, errors


def view(page: Any, name: str) -> None:
    page.click(f"nav.views button[data-view='{name}']")


def chips(page: Any) -> str:
    return str(page.inner_text(f"[data-node='{DRIVE}'] .chips"))


def test_nodes_and_registers_need_control_to_write(page: Any, server: WebServer) -> None:
    assert "nominal" in page.inner_text(f"[data-node='{DRIVE}']")
    view(page, "registers")
    row = page.locator("[data-register='demo.amplitude']")
    row.wait_for()
    row.locator("input").fill("2.5")
    assert row.locator("button", has_text="Write").is_disabled()  # nobody has control

    page.click("text=Take control")
    page.wait_for_selector("text=you have control")
    row.locator("button", has_text="Write").click()
    page.wait_for_selector("[data-register='demo.amplitude'] input.dirty", state="detached")
    assert row.locator("input").input_value() == "2.5"


def test_enable_stop_all_and_the_lease_of_a_closed_page(browser: Any, page: Any, server: WebServer) -> None:
    page.click("text=Take control")
    view(page, "control")
    page.click("#enable")
    page.wait_for_function(
        f"() => document.querySelector(\"[data-node='{DRIVE}'] .chips\").innerText.includes('engaged')"
    )
    page.click("#stop-all")
    page.wait_for_function(
        f"() => !document.querySelector(\"[data-node='{DRIVE}'] .chips\").innerText.includes('engaged')"
    )

    page.click("#enable")
    page.wait_for_function(
        f"() => document.querySelector(\"[data-node='{DRIVE}'] .chips\").innerText.includes('engaged')"
    )
    page.keyboard.press("Escape")  # STOP ALL from the keyboard
    page.wait_for_function(
        f"() => !document.querySelector(\"[data-node='{DRIVE}'] .chips\").innerText.includes('engaged')"
    )

    # A second page watches while the operator's page closes with the drive enabled.
    page.click("#enable")
    page.wait_for_function(
        f"() => document.querySelector(\"[data-node='{DRIVE}'] .chips\").innerText.includes('engaged')"
    )
    viewer = browser.new_page()
    viewer.goto(server.url)
    viewer.wait_for_selector(f"[data-node='{DRIVE}'] .chip.on")
    assert "you have control" not in viewer.inner_text("header")
    page.close()
    viewer.wait_for_selector(f"[data-node='{DRIVE}'] .chip.on", state="detached", timeout=5000)
    viewer.wait_for_selector("text=nobody has control")
    viewer.close()


def test_a_viewer_can_stop_and_e_stop(browser: Any, page: Any, server: WebServer) -> None:
    viewer = browser.new_page()
    viewer.goto(server.url)
    viewer.wait_for_selector(f"[data-node='{DRIVE}']")
    viewer.click("#estop")
    viewer.wait_for_selector(f"[data-node='{DRIVE}'] .chip.bad")  # E-stop latched
    assert "E-stop latched" in chips(viewer)
    viewer.close()


def test_plots_show_the_telemetry(page: Any) -> None:
    view(page, "plots")
    page.wait_for_selector("#plot-source option", state="attached")
    page.select_option("#plot-source", label=page.inner_text("#plot-source option:has-text('telemetry')"))
    page.click("#add-source")
    page.wait_for_selector("#plot-main canvas")
    page.wait_for_function("() => /[1-9][0-9]* messages/.test(document.body.innerText)")
    legend = page.inner_text("#plot-main .u-legend")
    assert "10/telemetry value[0]" in legend and "10/telemetry value[1]" in legend
    page.click("#stop-all")  # commands become markers on the time axis
    page.wait_for_function("() => markers.some(m => m.text === 'STOP ALL' && m.at > plotEnd - 10)")


def test_the_phone_layout_keeps_the_stops_on_screen(browser: Any, server: WebServer) -> None:
    page = browser.new_page(viewport=PHONE)
    page.goto(server.url)
    page.wait_for_selector(f"[data-node='{DRIVE}']")
    for name in ("registers", "control", "plots"):
        view(page, name)
        for button in ("#stop-all", "#estop"):
            box = page.locator(button).bounding_box()
            assert box is not None and box["y"] >= 0 and box["y"] + box["height"] <= PHONE["height"]
    nav = page.locator("nav.views").bounding_box()
    assert nav is not None and nav["y"] + nav["height"] >= PHONE["height"] - 1  # at the bottom
    page.close()


def test_the_pin_login(browser: Any, dsdl: Path) -> None:
    with WebServer(pin="2468") as web:
        page = browser.new_page()
        page.goto(web.url)
        page.wait_for_selector("#pin")
        page.fill("#pin", "1111")
        page.click("text=Log in")
        page.wait_for_selector(".toast.bad")
        page.fill("#pin", "2468")
        page.click("text=Log in")
        page.wait_for_selector("#pin", state="hidden")
        page.wait_for_selector("#connect")  # not connected: the bus view
        page.close()


def test_startup_aid_steps_with_the_readings_and_the_motor_confirmation(page: Any) -> None:
    dialogs: list[str] = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.accept()))
    view(page, "commission")
    page.click("nav.steps button[data-step='startup']")
    page.wait_for_selector("#startup-step:has-text('IDLE')")
    assert page.locator("#startup-start").is_disabled()  # nobody has control
    page.click("text=Take control")
    page.click("#startup-start")
    page.wait_for_selector("#startup-step:has-text('PWM_DISABLE')")
    assert "WITHOUT a motor" in dialogs[-1]

    def next_until(name: str) -> None:
        page.click("#startup-next")
        page.wait_for_selector(f"#startup-step:has-text('{name}')")

    for name in ("ADC_OFFSET_CAL", "ADC_NOISE_FLOOR", "DUTY_FORCE_LOW", "DUTY_FORCE_MID", "DUTY_FORCE_HIGH"):
        next_until(name)
    next_until("DC_LINK_VOLTAGE_CHECK")
    page.fill("#startup-vdc", "48")
    next_until("GATE_DRIVER_ENABLE_CHECK")
    next_until("CONNECT_MOTOR")
    assert page.inner_text("#startup-next") == "Motor connected: continue"
    next_until("PHASE_ADC_ALIGNMENT")
    assert "voltage on the motor" in dialogs[-1]
    next_until("CURRENT_SENSE_CALIBRATION")
    page.fill("#startup-current", "0.85")
    next_until("DONE")
    page.wait_for_selector("#startup-calibration:has-text('gain_a')")

    page.click("#startup-start")
    page.wait_for_selector("#startup-step:has-text('PWM_DISABLE')")
    page.click("#stop-all")  # aborts the aid as well
    page.wait_for_selector("#startup-step:has-text('FAULT')")


def test_motor_identification_confirms_the_shaft_reviews_and_applies(page: Any, server: WebServer) -> None:
    dialogs: list[str] = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.accept()))
    view(page, "commission")
    page.click("nav.steps button[data-step='identify']")
    page.wait_for_selector("#ident-step:has-text('IDLE')")
    assert page.locator("#ident-start").is_disabled()  # nobody has control
    page.click("text=Take control")
    page.check("#ident-measurements input[value='M3']")
    page.click("#ident-start")
    page.wait_for_selector("#ident-shaft-free", state="visible")
    assert "M3 turn the motor" in dialogs[-1]
    page.click("#ident-shaft-free")
    assert "Is the shaft free" in dialogs[-1]
    page.wait_for_selector("#ident-step:has-text('DONE')")
    page.wait_for_selector("tr[data-result='flux_pm']")
    assert "passed" in page.inner_text("td[data-measured='M3']")
    # The review: R measured 0.12 against the setting 0.15.
    row = page.locator("tr[data-result='R']")
    assert "0.12 Ohm" in row.inner_text() and "-20.0 %" in row.inner_text()
    page.click("#ident-apply")
    page.wait_for_selector(".toast:has-text('Applied 6 setting(s) and stored them')")
    assert server.get(f"/api/nodes/{DRIVE}/registers/unimoc.motor.stator.R")["text"].startswith("0.12")

    # M4: not one turn; the pole pairs corrected and turned again; then confirmed.
    for name in ("M1", "M2", "M3"):
        page.uncheck(f"#ident-measurements input[value='{name}']")
    page.check("#ident-measurements input[value='M4']")
    page.click("#ident-start")
    page.click("#ident-shaft-free")
    page.wait_for_selector("#ident-turn", state="visible")
    assert "15" in page.inner_text("#ident-turn")
    page.fill("#ident-pole-pairs", "7")
    page.click("#ident-turn-repeat")
    page.click("#ident-shaft-free")
    page.wait_for_selector("#ident-turn:has-text('turned 7')", state="visible")
    page.click("#ident-turn-yes")
    page.wait_for_selector("#ident-turn", state="hidden")


def test_controller_design_write_and_step(page: Any) -> None:
    page.on("dialog", lambda dialog: dialog.accept())
    view(page, "commission")
    page.click("nav.steps button[data-step='controller']")
    page.wait_for_selector("#tune-motor:has-text('0.15 Ohm')")
    assert page.get_attribute("#tune-current", "placeholder") == "now 2000"
    page.click("text=Take control")
    page.fill("#tune-current", "1000")
    page.click("#tune-design")
    page.wait_for_selector("#tune-proposal")
    assert "unimoc.control.current.kp_d" in page.inner_text("#tune-proposal")
    page.click("#tune-write")
    page.wait_for_selector(".toast:has-text('Wrote 4 gain(s)')")
    assert page.locator("#step-run").is_disabled()  # the drive is not enabled
    page.click("#tune-enable")
    page.wait_for_selector("#step-run:not([disabled])")
    page.click("#step-run")
    page.wait_for_selector("#step-metrics:has-text('Overshoot')")
    assert page.locator("#step-plot canvas").count() >= 1
    page.click("#step-run")  # again: the first one stays as the previous step
    page.wait_for_selector("#step-plot .u-legend:has-text('previous')")
    page.click("#tune-disable")
