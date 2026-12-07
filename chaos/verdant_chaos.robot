*** Settings ***
Documentation       Chaos tests for Verdant: break things on purpose, assert the
...                 system recovers on its own, and record the time to recover.
...
...                 fault_to_recovered_s: from injecting the fault until the
...                 system is healthy again, measured by this suite.
...                 alert_to_resolved_s: the remediator's own incident record,
...                 from the alert firing to the alert resolving.
...
...                 Run with chaos/run.sh. The remediator has a 10 minute cooldown
...                 per action, so wait 10 minutes between full runs.
Library             ChaosLibrary.py    api_url=${API_URL}    output_dir=${OUTPUT_DIR}
Suite Setup         Verdant Should Be Healthy
Test Teardown       Restore Cluster


*** Variables ***
${API_URL}                  http://localhost:30080
${BAD_IMAGE}                dignoscarlito/verdant:chaos-does-not-exist
${DISK_FILL_PCT}            92
${DISK_ALERT_PCT}           85
${POD_TIMEOUT}              180
${REMEDIATION_TIMEOUT}      600


*** Test Cases ***
Kubernetes Replaces A Killed Pod
    [Documentation]    v1's manual `kubectl delete pod`, now automated and timed.
    [Tags]    self-healing
    ${t0}=    Start Timer
    ${killed}=    Kill App Pod
    Wait Until New Pod Ready    ${killed}    timeout=${POD_TIMEOUT}
    ${seconds}=    Seconds Since    ${t0}
    Record Recovery Time    kill-pod    ${seconds}    notes=Kubernetes self-healing, no remediator involved

Remediator Rolls Back A Bad Image
    [Documentation]    Deploy an image tag that does not exist. The old pod keeps
    ...    serving (maxUnavailable 0); VerdantBadImage fires and the remediator
    ...    rolls the Deployment back to the previous revision.
    [Tags]    remediation    rollback
    ${good}=    Current App Image
    ${since}=    Now Iso
    ${t0}=    Start Timer
    Deploy Image    ${BAD_IMAGE}
    Wait Until App Image Is    ${good}    timeout=${REMEDIATION_TIMEOUT}
    ${seconds}=    Seconds Since    ${t0}
    Verdant Should Be Healthy
    ${incident_s}=    Automation Incident Should Be Resolved
    ...    VerdantBadImage: auto rollback    ${since}
    Record Recovery Time    bad-image    ${seconds}    ${incident_s}    VerdantBadImage -> rollback

Remediator Cleans A Full Disk
    [Documentation]    Fill the root disk past the alert threshold with a runaway
    ...    "log" in the /var/log/verdant spool. NodeDiskAlmostFull fires and the
    ...    remediator asks the janitor to clean up.
    [Tags]    remediation    disk
    ${since}=    Now Iso
    ${t0}=    Start Timer
    ${pct}=    Fill Node Disk To    ${DISK_FILL_PCT}
    Should Be True    ${pct} > ${DISK_ALERT_PCT}    disk only reached ${pct}%
    Wait Until Disk Usage Below    ${DISK_ALERT_PCT}    timeout=${REMEDIATION_TIMEOUT}
    ${seconds}=    Seconds Since    ${t0}
    ${incident_s}=    Automation Incident Should Be Resolved
    ...    NodeDiskAlmostFull: auto disk cleanup    ${since}
    Record Recovery Time    disk-full    ${seconds}    ${incident_s}    NodeDiskAlmostFull -> janitor cleanup
