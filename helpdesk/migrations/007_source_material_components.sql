-- Keep one ordinary/root turn per real message. Explicit derived questions
-- may share that source only with immutable same-material provenance.
CREATE TABLE turns_with_components(
 id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES cases(id), question_id TEXT REFERENCES questions(id),
 message_id TEXT NOT NULL REFERENCES messages(id), question_version TEXT REFERENCES question_versions(id),
 context_revision INTEGER, intent TEXT NOT NULL, created_at TEXT NOT NULL
);
INSERT INTO turns_with_components(rowid,id,case_id,question_id,message_id,question_version,context_revision,intent,created_at)
 SELECT rowid,id,case_id,question_id,message_id,question_version,context_revision,intent,created_at FROM turns;
DROP TABLE turns;
ALTER TABLE turns_with_components RENAME TO turns;
CREATE INDEX turns_by_original_message ON turns(message_id);

CREATE TABLE turn_source_components(
 turn_id TEXT PRIMARY KEY REFERENCES turns(id) DEFERRABLE INITIALLY DEFERRED,
 root_turn_id TEXT NOT NULL REFERENCES turns(id),
 source_message_id TEXT NOT NULL REFERENCES messages(id),
 question_id TEXT NOT NULL REFERENCES questions(id),
 question_version TEXT NOT NULL REFERENCES question_versions(id),
 material_version TEXT NOT NULL REFERENCES material_versions(id),
 printed_number TEXT NOT NULL,
 UNIQUE(source_message_id,printed_number)
);

CREATE TRIGGER turns_require_one_root_or_verified_component
BEFORE INSERT ON turns
WHEN EXISTS(SELECT 1 FROM turns WHERE message_id=NEW.message_id)
  OR EXISTS(SELECT 1 FROM turn_source_components WHERE turn_id=NEW.id)
BEGIN
 SELECT CASE WHEN NOT EXISTS(
   SELECT 1 FROM turn_source_components component
   JOIN turns root ON root.id=component.root_turn_id
   JOIN questions root_question ON root_question.id=root.question_id
   JOIN question_versions root_version ON root_version.id=root.question_version
   JOIN questions question ON question.id=component.question_id
   JOIN question_versions version ON version.id=component.question_version
   WHERE component.turn_id=NEW.id AND root.message_id=NEW.message_id
     AND root.case_id=NEW.case_id AND root.intent='NEW'
     AND NOT EXISTS(SELECT 1 FROM turn_source_components parent WHERE parent.turn_id=root.id)
     AND component.source_message_id=NEW.message_id
     AND component.question_id=NEW.question_id AND component.question_id!=root.question_id
     AND component.question_version=NEW.question_version AND version.question_id=NEW.question_id
     AND version.source_message=NEW.message_id AND question.case_id=NEW.case_id
     AND question.material_id=root_question.material_id
     AND component.material_version=version.material_version
     AND version.material_version=root_version.material_version
     AND component.printed_number=json_extract(version.payload,'$.number')
     AND component.printed_number!=json_extract(root_version.payload,'$.number')
     AND NEW.context_revision=question.context_revision AND NEW.intent='SUBQUESTION'
 ) THEN RAISE(ABORT,'ONE_ROOT_OR_VERIFIED_MATERIAL_COMPONENT_REQUIRED') END;
END;

CREATE TRIGGER turns_keep_original_source
BEFORE UPDATE OF message_id ON turns WHEN NEW.message_id!=OLD.message_id
BEGIN SELECT RAISE(ABORT,'TURN_ORIGINAL_SOURCE_IMMUTABLE'); END;

CREATE TRIGGER turn_components_keep_provenance
BEFORE UPDATE ON turn_source_components
BEGIN SELECT RAISE(ABORT,'MATERIAL_COMPONENT_PROVENANCE_IMMUTABLE'); END;

CREATE TRIGGER turn_components_keep_live_provenance
BEFORE DELETE ON turn_source_components WHEN EXISTS(SELECT 1 FROM turns WHERE id=OLD.turn_id)
BEGIN SELECT RAISE(ABORT,'MATERIAL_COMPONENT_PROVENANCE_IMMUTABLE'); END;

-- One source may link each explicitly verified question to the same material
-- performance unit. Ordinary repeated links still remain idempotent.
CREATE TABLE performance_links_with_components(
 id TEXT PRIMARY KEY,
 unit_id TEXT NOT NULL REFERENCES performance_units(id),
 message_id TEXT NOT NULL REFERENCES messages(id),
 question_id TEXT REFERENCES questions(id), turn_id TEXT REFERENCES turns(id),
 question_version TEXT REFERENCES question_versions(id),
 link_kind TEXT NOT NULL CHECK(link_kind IN ('FIRST','SUBQUESTION','FOLLOWUP','SUPPLEMENT','CORRECTION','DISPUTE','DELIVERY','OTHER')),
 reason TEXT NOT NULL, linked_at TEXT NOT NULL,
 UNIQUE(unit_id,message_id,question_id,link_kind)
);
INSERT INTO performance_links_with_components SELECT * FROM performance_links;
DROP TABLE performance_links;
ALTER TABLE performance_links_with_components RENAME TO performance_links;

INSERT INTO schema_migrations(version) VALUES(7);
