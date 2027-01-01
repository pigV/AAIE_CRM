SELECT COUNT(*) = 3 FROM sqlite_schema
 WHERE type='table' AND name IN
 ('student_planning_profiles','student_planning_followups','student_planning_history');
