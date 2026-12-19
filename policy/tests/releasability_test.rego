package openddil.releasability_test

# Run by .github/workflows/tests-policy.yml with the OPA version Topaz embeds.
# The CI job lays the files out as Topaz mounts them (a bundle rooted at
# `openddil`, with the users corpus at openddil/data.yaml), so the shipped
# corpus is data.openddil.users here, exactly as in the PDP.
#
# This file is not part of what Topaz loads: the chart and compose mount
# releasability.rego by name.

import data.openddil.releasability

# Invented subjects. No real person, nation or holder.
users_fixture := {
	"t_holder": {"nations": ["ATL"], "role": "operator", "holds": {"data_rights_holder": ["H1"]}},
	"t_plain": {"nations": ["ATL"], "role": "operator"},
	"t_holds_list": {"nations": ["ATL"], "role": "operator", "holds": ["H1"]},
	"t_holds_string": {"nations": ["ATL"], "role": "operator", "holds": "H1"},
	"t_grant": {"nations": ["ATL"], "role": "operator", "grants": ["link_control"]},
	"t_grant_messy": {"nations": ["ATL"], "role": "operator", "grants": ["b_grant", "link_control", "b_grant", 7, null, {"x": 1}, ["y"], true]},
	"t_grants_string": {"nations": ["ATL"], "role": "operator", "grants": "link_control"},
	"t_grants_object": {"nations": ["ATL"], "role": "operator", "grants": {"link_control": true}},
	"t_grants_number": {"nations": ["ATL"], "role": "operator", "grants": 1},
}

decision_for(subject) := d if {
	d := releasability.decision with input as {"subject": subject}
		with data.openddil.users as users_fixture
}

test_holds_pass_through_unchanged if {
	decision_for("t_holder").holds == {"data_rights_holder": ["H1"]}
}

test_no_holds_key_reads_empty if {
	decision_for("t_plain").holds == {}
}

test_holds_that_are_a_list_read_empty if {
	decision_for("t_holds_list").holds == {}
}

test_holds_that_are_a_string_read_empty if {
	decision_for("t_holds_string").holds == {}
}

test_an_unknown_subject_gets_a_total_decision_with_empty_holds if {
	d := decision_for("t_nobody")
	d.holds == {}
	d.allow == false
	d.subject_known == false
}

test_holds_do_not_change_nations if {
	decision_for("t_holder").allowed_nations == decision_for("t_plain").allowed_nations
}

# The fields the gateway reads. A missing one would read as a PDP outage.
test_the_decision_carries_every_field if {
	object.keys(decision_for("t_plain")) == {
		"accepts", "allow", "allowed_nations", "corpus_version", "grants", "holds",
		"policy_version", "registry_version", "role", "subject_known",
		"trust_on_behalf_of",
	}
}

# The shipped corpus, as mounted: every subject is known and holds nothing.
# A grant beyond nation is a ruling, and changes this test on purpose.
test_the_shipped_corpus_is_loaded if {
	count(data.openddil.users) > 0
}

test_every_shipped_subject_has_a_total_decision_and_no_holds if {
	every name, _ in data.openddil.users {
		d := releasability.decision with input as {"subject": name}
		d.subject_known == true
		d.holds == {}
	}
}

test_a_link_control_grant_reads_through if {
	decision_for("t_grant").grants == ["link_control"]
}

test_no_grants_field_reads_empty if {
	decision_for("t_plain").grants == []
}

test_grants_are_sorted_and_unique_and_drop_non_strings if {
	decision_for("t_grant_messy").grants == ["b_grant", "link_control"]
}

test_grants_that_are_a_string_an_object_or_a_number_read_empty if {
	decision_for("t_grants_string").grants == []
	decision_for("t_grants_object").grants == []
	decision_for("t_grants_number").grants == []
}

test_a_grant_changes_nothing_else if {
	g := decision_for("t_grant")
	p := decision_for("t_plain")
	g.allow == p.allow
	g.allowed_nations == p.allowed_nations
	g.role == p.role
	g.holds == p.holds
}

test_an_unknown_subject_has_empty_grants_and_a_defined_decision if {
	d := decision_for("t_nobody")
	d.grants == []
	d.allow == false
}

test_every_shipped_subject_has_no_grants_today if {
	every name, _ in data.openddil.users {
		d := releasability.decision with input as {"subject": name}
		d.grants == []
	}
}
