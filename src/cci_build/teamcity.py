"""
    Teamcity service message support.

    Each of these methods suppress the output of Teamcity service messages if the
    code is not running on a build pipeline. This is checked by checking for the
    'TEAMCITY_VERSION' environment variable.

    see:
      - https://www.jetbrains.com/help/teamcity/service-messages.html
"""
import os
import re

from conan.api.output import ConanOutput


def teamcity_message(text: str, error_details: str, status="NORMAL") -> None:
    if "TEAMCITY_VERSION" in os.environ:
        # TeamCity syntax: ##teamcity[message text='<message text>' errorDetails='<error details>' status='<status value>']
        print(
            f"##teamcity[message text='{_escape_teamcity_value(text)}' errorDetails='{_escape_teamcity_value(error_details)}' status='{status}']",
            flush=True)


def teamcity_build_statistic(log, key: str, value: float) -> None:
    """
        Log a TeamCity service message to publish a build statistic.
    """
    log.info(f"Build statistic '{key}': {value}")

    if "TEAMCITY_VERSION" in os.environ:
        print(f"##teamcity[buildStatisticValue key='{_escape_teamcity_value(key)}' value='{_escape_teamcity_value(value)}']", flush=True)


def publish_teamcity_artifact(log, name: str, path: str) -> None:
    """
        Log a TeamCity message to publish a build artefact.
    """
    log.info(f"Publishing artifact '{name}' from path: {path}")

    if "TEAMCITY_VERSION" in os.environ:
        # TeamCity syntax: ##teamcity[publishArtifacts '<path> => <target>']
        print(f"##teamcity[publishArtifacts '{_escape_teamcity_value(path)} => {_escape_teamcity_value(name)}']", flush=True)

def teamcity_build_status(log: ConanOutput, status: str) -> None:
    """
        Log a TeamCity message to report the build status
    """
    log.info(f"Build status '{status}'")

    if "TEAMCITY_VERSION" in os.environ:
        print(f"##teamcity[buildStatus text='{_escape_teamcity_value(status)}' ]", flush=True)


_TC_PROBLEM_DESCRIPTION_MAX = 4000
_TC_PROBLEM_IDENTITY_MAX = 60


def teamcity_build_problem(log: ConanOutput, description: str, identity: str | None = None) -> None:
    """
        Log a TeamCity message to report a build problem, which marks the build as failed.

        The description is truncated to 4000 characters. The optional identity should stay the
        same across builds for the same problem, and is converted to a valid Java identifier of
        at most 60 characters; if omitted, TeamCity derives it from the description.

        see:
          - https://www.jetbrains.com/help/teamcity/service-messages.html#Reporting+Build+Problems
    """
    log.error(f"Build problem: {description}")

    if "TEAMCITY_VERSION" in os.environ:
        message = f"##teamcity[buildProblem description='{_escape_teamcity_value(description[:_TC_PROBLEM_DESCRIPTION_MAX])}'"
        if identity:
            message += f" identity='{_teamcity_identity(identity)}'"
        print(f"{message}]", flush=True)


def _teamcity_identity(value: str) -> str:
    """
        Convert a value to a valid TeamCity problem identity: a Java identifier of at most 60 characters.
    """
    identity = re.sub(r"\W", "_", value)
    if identity[:1].isdigit():
        identity = f"_{identity}"
    return identity[:_TC_PROBLEM_IDENTITY_MAX]


# Define the translation table once at the module level
_TC_ESCAPE_TABLE = str.maketrans({
    '|': '||',
    "'": "|'",
    '[': '|[',
    ']': '|]',
    '\n': '|n',
    '\r': '|r'
})

def _escape_teamcity_value(value: str) -> str:
    """
        Escape names/values/messages that are to be put into TeamCity service messages.
    """
    if not isinstance(value, str):
        value = str(value)
    return value.translate(_TC_ESCAPE_TABLE)

