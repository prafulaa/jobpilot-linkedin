"""Tests for core.classifier heuristic fallback rules."""
import pytest
from core.classifier import DECLINE, classify, is_decline


def test_eeo_decline():
    assert is_decline(DECLINE) is True
    assert classify("What is your gender?") == DECLINE
    assert classify("Race / Ethnicity") == DECLINE
    assert classify("Are you a protected veteran?") == DECLINE
    assert classify("Do you have a disability?") == DECLINE


def test_sponsorship_and_authorization():
    assert classify("Will you now or in the future require sponsorship?") == "No"
    assert classify("Are you legally authorized to work in the US?") == "Yes"
    assert classify("What is your citizenship status?") == "U.S. Citizen/Permanent Resident"


def test_clearance_and_background():
    assert classify("Do you hold an active Top Secret security clearance?") == "No"
    assert classify("Are you willing to undergo a background check?") == "Yes"
    assert classify("Are you willing to take a drug test?") == "Yes"


def test_experience_and_skills():
    # Total years of experience
    assert classify("How many years of experience do you have?") == "2"

    # Known skill (Python, SQL)
    assert classify("How many years of experience with Python do you have?") == "2"
    assert classify("Do you have hands-on experience with SQL?") == "Yes"

    # Unknown skill -> should return None (park, never guess)
    assert classify("How many years of experience with COBOL do you have?") is None
    assert classify("Do you have experience working with Erlang?") is None


def test_custom_skills():
    custom_skills = ["rust", "solidity"]
    assert classify("How many years of experience with Rust do you have?", known_skills=custom_skills) == "2"
    assert classify("Do you have experience with Solidity?", known_skills=custom_skills) == "Yes"
    assert classify("How many years of experience with Python do you have?", known_skills=custom_skills) is None


def test_work_arrangements():
    assert classify("Are you comfortable working in a hybrid environment?") == "Yes"
    assert classify("Are you willing to relocate for this position?") == "Yes"
    assert classify("Are you open to occasional travel?") == "Yes"


def test_platform_source():
    assert classify("How did you find this role?", platform="LinkedIn") == "LinkedIn"
    assert classify("How did you hear about us?", platform="Handshake") == "Handshake"
