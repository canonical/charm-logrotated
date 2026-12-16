#!/usr/bin/python3
"""Main module for functional testing."""

import json
import os
import time

import jubilant
import pytest
import tenacity

SERIES = ["resolute", "noble", "jammy", "focal"]

# Juju 3.x uses bases instead of series names.
SERIES_TO_BASE = {
    "resolute": "ubuntu@26.04",
    "noble": "ubuntu@24.04",
    "jammy": "ubuntu@22.04",
    "focal": "ubuntu@20.04",
}

############
# FIXTURES #
############


@pytest.fixture(scope="module", params=SERIES)
def deploy_app(request, juju):
    """Deploy the logrotate charm as a subordinate of ubuntu.

    Yields the application name of the deployed logrotate charm.
    """
    release = request.param
    base = SERIES_TO_BASE[release]
    ubuntu_app = "ubuntu-{}".format(release)
    logrotate_app = "logrotate-{}".format(release)

    juju.deploy("ubuntu", ubuntu_app, base=base, channel="stable")
    juju.deploy(os.getenv("CHARM_PATH_{}".format(release.upper())), logrotate_app, base=base)
    juju.integrate(ubuntu_app, logrotate_app)

    juju.wait(lambda status: jubilant.all_active(status, logrotate_app), timeout=1200)
    yield logrotate_app


@pytest.fixture(scope="module")
def unit(juju, deploy_app):
    """Return the name of the logrotate unit we've deployed."""
    return next(iter(juju.status().get_units(deploy_app)))


def set_config_and_wait(juju, app, config):
    """Apply config to an application and wait until it settles as active."""
    juju.config(app, config)
    juju.wait(
        lambda status: jubilant.all_active(status, app) and jubilant.all_agents_idle(status, app),
        timeout=300,
    )


def parse_logrotate_config(content):
    """Parse logrotate config content into a canonical form."""
    config = []
    configs = []
    for row in content.strip().split("\n"):
        row = row.rstrip()
        if not row:
            continue
        elif "{" in row:
            config = [row]
        elif "}" in row:
            config.append(row)
            configs.append("\n".join(config))
        else:
            config.append(row)
    return configs


def change_override_option(juju, app, path, **directives):
    """Apply changes to override option."""
    test_size = directives.get("size")
    test_rotate = directives.get("rotate")
    test_interval = directives.get("interval")
    test_override_option = {"path": path}
    if test_size:
        test_override_option["size"] = test_size
    if test_rotate:
        test_override_option["rotate"] = test_rotate
    if test_interval:
        test_override_option["interval"] = test_interval

    set_config_and_wait(juju, app, {"override": json.dumps([test_override_option])})
    time.sleep(5)  # waiting is not enough, gives some time for the config to change


#########
# TESTS #
#########


def test_deploy(juju, deploy_app):
    """Test the deployment."""
    assert juju.status().apps[deploy_app].is_active


def test_configure_cron_daily(juju, deploy_app):
    """Test configuring cron.daily schedule for the deployment."""
    set_config_and_wait(
        juju,
        deploy_app,
        {"logrotate-cronjob-frequency": "daily", "update-cron-daily-schedule": "set,07:00"},
    )
    config = juju.config(deploy_app)

    assert config["logrotate-cronjob-frequency"] == "daily"
    assert config["update-cron-daily-schedule"] == "set,07:00"

    set_config_and_wait(
        juju,
        deploy_app,
        {
            "logrotate-cronjob-frequency": "daily",
            "update-cron-daily-schedule": "random,06:00,08:20",
        },
    )
    config = juju.config(deploy_app)

    assert config["logrotate-cronjob-frequency"] == "daily"
    assert config["update-cron-daily-schedule"] == "random,06:00,08:20"


def test_reconfigure_cronjob_frequency(juju, deploy_app, unit, file_exists):
    """Test reconfiguration of cronjob frequency."""
    set_config_and_wait(juju, deploy_app, {"logrotate-cronjob-frequency": "weekly"})
    config = juju.config(deploy_app)

    # Retry because test fails sometimes when cron file isn't ready yet
    for attempt in tenacity.Retrying(
        stop=tenacity.stop_after_attempt(3),
        wait=tenacity.wait_exponential(multiplier=1, min=2, max=10),
    ):
        with attempt:
            assert file_exists("/etc/cron.weekly/charm-logrotate", unit)

    assert config["logrotate-cronjob-frequency"] == "weekly"
    assert not file_exists("/etc/cron.daily/charm-logrotate", unit)


def test_configure_override_01(juju, deploy_app, unit, file_contents):
    """Test configuring override for the deployment (interval)."""
    test_path = "/etc/logrotate.d/apt"
    test_rotate = 100
    test_interval = "monthly"
    change_override_option(juju, deploy_app, test_path, rotate=test_rotate, interval=test_interval)
    logrotate_config_content = parse_logrotate_config(file_contents(test_path, unit))
    for config in logrotate_config_content:
        assert test_interval in config
        assert f"rotate {test_rotate}" in config


def test_configure_override_02(juju, deploy_app, unit, file_contents):
    """Test configuring override for the deployment (interval and size)."""
    # test path | rotate | interval | size, size should take precedence over interval
    test_path = "/etc/logrotate.d/apt"
    test_size = "100M"
    test_rotate = 5
    test_interval = "monthly"
    change_override_option(
        juju,
        deploy_app,
        test_path,
        rotate=test_rotate,
        interval=test_interval,
        size=test_size,
    )
    logrotate_config_content = parse_logrotate_config(file_contents(test_path, unit))
    for config in logrotate_config_content:
        assert test_interval not in config
        assert f"size {test_size}" in config
        assert f"rotate {test_rotate}" in config


def test_configure_override_03(juju, deploy_app, unit, file_contents):
    """Test configuring override for the deployment (interval -> size)."""
    # Changing from size to interval, and the size should be removed when it's
    # not in override.

    # test path | rotate | size
    test_path = "/etc/logrotate.d/apt"
    test_size = "100k"
    test_rotate = 10
    change_override_option(juju, deploy_app, test_path, rotate=test_rotate, size=test_size)

    # test path | rotate | interval
    test_size = "100k"
    test_rotate = 20
    test_interval = "daily"
    change_override_option(juju, deploy_app, test_path, rotate=test_rotate, interval=test_interval)

    logrotate_config_content = parse_logrotate_config(file_contents(test_path, unit))
    for config in logrotate_config_content:
        assert test_interval in config
        assert f"size {test_size}" not in config
        assert f"rotate {test_rotate}" in config
