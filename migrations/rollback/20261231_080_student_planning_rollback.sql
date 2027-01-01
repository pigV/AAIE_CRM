-- Export the planning records before an approved rollback if the feature has been used.
DELETE FROM reminders WHERE source_module='student_planning';
DROP TABLE student_planning_history;
DROP TABLE student_planning_followups;
DROP TABLE student_planning_profiles;
