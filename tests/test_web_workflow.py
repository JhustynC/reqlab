from __future__ import annotations

import sys
import tempfile
import unittest
import json
import sqlite3
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from reqlab.agents import ProjectDefinitionAgent
from reqlab.models import Artifact, Fragment
from reqlab.services import ProjectApplicationService, project_export_payload
from reqlab.storage import SQLiteRepository


class FakeVectorStore:
    def __init__(self):
        self.fragments = {}
        self.upsert_calls = []
        self.delete_fragment_calls = []

    def index(self, project_id, fragments):
        self.fragments[project_id] = list(fragments)

    def upsert_fragments(self, project_id, fragments):
        self.upsert_calls.append((project_id, [item.fragment_id for item in fragments]))
        current = {item.fragment_id: item for item in self.fragments.get(project_id, [])}
        current.update({item.fragment_id: item for item in fragments})
        self.fragments[project_id] = list(current.values())

    def delete_fragments(self, project_id, fragment_ids):
        self.delete_fragment_calls.append((project_id, list(fragment_ids)))
        removed = set(fragment_ids)
        self.fragments[project_id] = [
            item for item in self.fragments.get(project_id, []) if item.fragment_id not in removed
        ]

    def retrieve(self, project_id, query, top_k=12):
        del query
        return [(fragment, 0.9) for fragment in self.fragments.get(project_id, [])[:top_k]]

    def has_project(self, project_id):
        return bool(self.fragments.get(project_id))

    def delete_project(self, project_id):
        self.fragments.pop(project_id, None)


class FakeDeepSeekClient:
    model = "fake-deepseek"
    configured = True

    def __init__(self):
        self.prompts = []

    def complete_json(self, system_prompt, user_prompt, temperature=0.1, timeout=120):
        del system_prompt, temperature, timeout
        self.prompts.append(user_prompt)
        if "Tarea exclusiva del agente" in user_prompt:
            if "Expresar necesidades de los actores" in user_prompt:
                description = "Como operador, quiero registrar solicitudes, para mantener su seguimiento"
                criteria = ["La solicitud queda registrada con un identificador."]
                relations = ["RF-001"]
            elif "Identificar atributos de calidad" in user_prompt:
                description = "El sistema deberá conservar el registro de cada solicitud según la política declarada."
                criteria = []
                relations = ["RF-001"]
            else:
                description = "El sistema deberá permitir registrar una solicitud."
                criteria = []
                relations = []
            return {
                "artifacts": [
                    {
                        "title": "Registro de solicitudes",
                        "description": description,
                        "priority": "Alta",
                        "source_fragments": ["SRC-001-F001"],
                        "status": "propuesto",
                        "acceptance_criteria": criteria,
                        "related_artifacts": relations,
                    }
                ]
            }
        if "Extrae hallazgos" in user_prompt:
            return {
                "findings": [{"dimension": "project_goal", "statement": "Centralizar solicitudes.", "source_fragments": ["SRC-001-F001"]}],
                "uncertainties": [{"dimension": "out_of_scope", "description": "No se indican exclusiones.", "source_fragments": []}],
            }
        if "Fusiona resúmenes" in user_prompt:
            return {"findings": [], "uncertainties": []}
        if "Construye un perfil provisional" in user_prompt:
            values = {
                "project_goal": ("Centralizar la atención de solicitudes.", "high"),
                "problem": ("El seguimiento actual es disperso.", "medium"),
                "actors": ("Operador y responsable de atención.", "high"),
                "scope": ("Registrar y dar seguimiento a solicitudes.", "high"),
                "out_of_scope": ("", "missing"),
                "business_and_legal_constraints": ("Conservar el estado y el responsable.", "medium"),
                "quality_expectations": ("", "missing"),
                "known_conflicts": ("No se detectaron contradicciones explícitas.", "high"),
            }
            return {
                "profile": [
                    {"dimension": dimension, "value": value, "source_fragments": ["SRC-001-F001"] if value else [], "confidence": confidence}
                    for dimension, (value, confidence) in values.items()
                ],
                "questions": [
                    {"dimension": "out_of_scope", "question": "¿Qué queda fuera del alcance?", "rationale": "El corpus no incluye exclusiones.", "source_fragments": []},
                    {"dimension": "quality_expectations", "question": "¿Qué expectativas de calidad deben verificarse?", "rationale": "No hay atributos de calidad explícitos.", "source_fragments": []},
                ],
            }
        return {"artifact": {}}


class RecoverableFakeDeepSeekClient(FakeDeepSeekClient):
    def __init__(self):
        super().__init__()
        self.fail_hu_once = True

    def complete_json(self, system_prompt, user_prompt, temperature=0.1, timeout=120):
        if (
            self.fail_hu_once
            and "Tarea exclusiva del agente" in user_prompt
            and "Expresar necesidades de los actores" in user_prompt
        ):
            self.prompts.append(user_prompt)
            self.fail_hu_once = False
            raise RuntimeError("Fallo transitorio controlado en HU")
        return super().complete_json(system_prompt, user_prompt, temperature, timeout)


class RecoverableDefinitionClient(FakeDeepSeekClient):
    def __init__(self):
        super().__init__()
        self.fail_synthesis_once = True

    def complete_json(self, system_prompt, user_prompt, temperature=0.1, timeout=120):
        if self.fail_synthesis_once and "Construye un perfil provisional" in user_prompt:
            self.prompts.append(user_prompt)
            self.fail_synthesis_once = False
            raise RuntimeError("Fallo transitorio controlado en síntesis")
        return super().complete_json(system_prompt, user_prompt, temperature, timeout)


class WebWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.repository = SQLiteRepository(root / "requirements.db")
        self.vector_store = FakeVectorStore()
        self.client = FakeDeepSeekClient()
        self.service = ProjectApplicationService(
            self.repository,
            self.vector_store,
            root,
            self.client,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_project_ingestion_and_definition_are_persistent(self):
        project = self.service.create_project("Mesa de ayuda", "Gestiona solicitudes", "soporte")
        source = self.service.ingest(
            project["id"],
            "descripcion.txt",
            b"El operador registra solicitudes de soporte.\n\nCada solicitud conserva su estado y responsable.",
            "text/plain",
        )
        self.assertEqual("indexed", source["status"])
        self.assertGreater(self.repository.count_fragments(project["id"]), 0)

        self.service.analyze_definition(project["id"])
        questions = self.repository.list_questions(project["id"])
        self.assertTrue(all(not item["required"] for item in questions if item["origin"] == "core"))
        self.assertEqual(2, len([item for item in questions if item["origin"] == "dynamic"]))
        for question in questions:
            if question["required"]:
                self.repository.save_answer(project["id"], question["question_key"], "Respuesta controlada para la prueba.")
        profile = self.service.confirm_definition(project["id"])

        self.assertTrue(self.repository.get_project(project["id"])["definition_confirmed"])
        self.assertEqual("Centralizar la atención de solicitudes.", profile["project_goal"])
        self.assertTrue(any(item.fragment_id.startswith("USR-DEF-") for item in self.repository.list_fragments(project["id"])))

    def test_complete_generation_flow_saves_three_agent_outputs(self):
        project = self.service.create_project("Mesa de ayuda", domain="soporte")
        self.service.ingest(
            project["id"],
            "fuente.txt",
            b"El operador registra solicitudes. Cada solicitud debe conservar su identificador y estado.",
            "text/plain",
        )
        self.service.analyze_definition(project["id"])
        for question in self.repository.list_questions(project["id"]):
            if question["required"]:
                self.repository.save_answer(project["id"], question["question_key"], "No aplica en este caso de prueba.")
        self.service.confirm_definition(project["id"])

        result = self.service.generate_artifacts(project["id"], limit_per_type=3)
        saved = self.repository.list_artifacts(project["id"])

        self.assertEqual(3, len(result["artifacts"]))
        self.assertEqual({"RF", "RNF", "HU"}, {item["artifact_type"] for item in saved})
        self.assertEqual(["RF-001"], next(item for item in saved if item["artifact_type"] == "HU")["related_artifacts"])
        self.assertTrue(all("status" in item["validation"] for item in saved))
        self.assertEqual("review", self.repository.get_project(project["id"])["status"])

    def test_failed_generation_resumes_from_first_pending_agent(self):
        client = RecoverableFakeDeepSeekClient()
        service = ProjectApplicationService(
            self.repository, self.vector_store, Path(self.temporary.name), client
        )
        project = service.create_project("Mesa reanudable", domain="soporte")
        service.ingest(
            project["id"],
            "fuente.txt",
            b"El operador registra solicitudes y conserva su estado para dar seguimiento.",
            "text/plain",
        )
        service.analyze_definition(project["id"])
        for question in self.repository.list_questions(project["id"]):
            if question["required"]:
                self.repository.save_answer(project["id"], question["question_key"], "Respuesta controlada.")
        service.confirm_definition(project["id"])

        with self.assertRaisesRegex(RuntimeError, "Fallo transitorio"):
            service.generate_artifacts(project["id"], limits_by_type={"RF": 2, "RNF": 2, "HU": 2})
        failed = self.repository.latest_run(project["id"])
        self.assertEqual("failed", failed["status"])
        self.assertEqual(["RF", "RNF"], failed["parameters"]["metrics"]["completed_types"])
        self.assertEqual(2, len(self.repository.list_artifacts(project["id"])))
        checkpoints = self.repository.list_run_checkpoints(failed["id"])
        self.assertIn("generation_agent:RF", checkpoints)
        self.assertIn("generation_agent:RNF", checkpoints)

        resumed = self.repository.start_run(
            project["id"],
            "generation",
            "orchestrator.main",
            service.run_parameters({"RF": 2, "RNF": 2, "HU": 2}),
        )
        result = service.generate_artifacts(
            project["id"],
            limits_by_type={"RF": 2, "RNF": 2, "HU": 2},
            run_id=resumed,
            resume_from_run_id=failed["id"],
        )

        generation_prompts = [p for p in client.prompts if "Tarea exclusiva del agente" in p]
        self.assertEqual(1, sum("Identificar capacidades" in p for p in generation_prompts))
        self.assertEqual(1, sum("Identificar atributos de calidad" in p for p in generation_prompts))
        self.assertEqual(2, sum("Expresar necesidades de los actores" in p for p in generation_prompts))
        self.assertEqual(3, len(result["artifacts"]))
        completed = self.repository.get_run(resumed)
        self.assertEqual("completed", completed["status"])
        self.assertEqual(failed["id"], completed["parameters"]["metrics"]["resumed_from_run_id"])
        self.assertTrue(completed["parameters"]["metrics"]["agents"]["RF"]["reused"])
        saved = self.repository.list_artifacts(project["id"])
        self.assertEqual({"RF", "RNF", "HU"}, {item["artifact_type"] for item in saved})
        self.assertTrue(all(item["version"] == 1 for item in saved))

    def test_definition_retry_reuses_completed_batches(self):
        client = RecoverableDefinitionClient()
        service = ProjectApplicationService(
            self.repository, self.vector_store, Path(self.temporary.name), client
        )
        project = service.create_project("Definición reanudable")
        service.ingest(
            project["id"],
            "fuente.txt",
            b"El operador registra solicitudes y el responsable consulta su estado.",
            "text/plain",
        )
        first_run = self.repository.start_run(project["id"], "definition", "definition.main")
        with self.assertRaisesRegex(RuntimeError, "Fallo transitorio"):
            service.analyze_definition(project["id"], run_id=first_run)
        self.repository.finish_run(first_run, "failed", "Fallo transitorio")
        self.assertTrue(self.repository.list_run_checkpoints(first_run))

        second_run = self.repository.start_run(project["id"], "definition", "definition.main")
        analysis = service.analyze_definition(
            project["id"], run_id=second_run, resume_from_run_id=first_run
        )
        self.repository.finish_run(second_run, "completed")
        batch_prompts = [p for p in client.prompts if "Extrae hallazgos" in p]
        synthesis_prompts = [p for p in client.prompts if "Construye un perfil provisional" in p]
        self.assertEqual(1, len(batch_prompts))
        self.assertEqual(2, len(synthesis_prompts))
        self.assertEqual(1, analysis["coverage"]["batch_count"])
        self.assertTrue(self.repository.list_run_checkpoints(second_run))

    def test_integral_lifecycle_from_unstructured_sources_to_export(self):
        project = self.service.create_project(
            "Flujo integral", "Prueba reproducible del recorrido completo", "servicios"
        )
        self.service.ingest_text(
            project["id"],
            "Correo del coordinador",
            "Necesitamos registrar solicitudes, consultar su estado y conservar un historial verificable.",
            "email",
        )
        self.service.ingest(
            project["id"],
            "entrevista.txt",
            b"El operador atiende solicitudes y el supervisor necesita revisar su seguimiento.",
            "text/plain",
        )
        self.service.analyze_definition(project["id"])
        for question in self.repository.list_questions(project["id"]):
            if question["required"]:
                self.repository.save_answer(
                    project["id"], question["question_key"], "Decisión confirmada para la prueba integral."
                )
        self.service.confirm_definition(project["id"])
        result = self.service.generate_artifacts(
            project["id"], limits_by_type={"RF": 3, "RNF": 3, "HU": 3}
        )
        approval = self.service.approve_all_artifacts(project["id"])
        payload = project_export_payload(self.repository, project["id"])
        exported_json = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(3, len(result["artifacts"]))
        self.assertEqual(3, approval["approved_count"])
        self.assertTrue(all(item["status"] == "aceptado" for item in payload["artifacts"]))
        self.assertEqual(2, len(payload["sources"]))
        self.assertTrue(payload["validation"])
        self.assertEqual("completed", payload["generation_run"]["status"])
        self.assertIn('"artifact_type": "RF"', exported_json)
        self.assertGreater(len(exported_json), 1000)
        self.assertEqual(3, project_export_payload(self.repository, project["id"])["validation"]["artifact_count"])

    def test_source_preview_and_deletion_invalidate_derived_content(self):
        project = self.service.create_project("Mesa de ayuda", domain="soporte")
        source = self.service.ingest(
            project["id"],
            "correo.txt",
            b"El operador recibe un correo informal. Luego registra y asigna la solicitud al tecnico disponible.",
            "text/plain",
        )
        preview = self.service.preview_source(project["id"], source["id"])
        self.assertIn("correo informal", preview["text"])
        self.assertGreater(preview["fragment_count"], 0)

        self.service.analyze_definition(project["id"])
        for question in self.repository.list_questions(project["id"]):
            if question["required"]:
                self.repository.save_answer(project["id"], question["question_key"], "Respuesta confirmada.")
        self.service.confirm_definition(project["id"])
        self.service.generate_artifacts(project["id"], limit_per_type=3)
        stored_path = Path(source["stored_path"])

        self.service.delete_source(project["id"], source["id"])

        self.assertFalse(stored_path.exists())
        self.assertEqual([], self.repository.list_sources(project["id"]))
        self.assertEqual([], self.repository.list_artifacts(project["id"]))
        self.assertEqual("created", self.repository.get_project(project["id"])["status"])
        self.assertFalse(self.repository.get_project(project["id"])["definition_confirmed"])
        deleted_ids = set(self.vector_store.delete_fragment_calls[-1][1])
        self.assertTrue(any(item.startswith("SRC-001-") for item in deleted_ids))
        self.assertTrue(any(item.startswith("USR-DEF-") for item in deleted_ids))

    def test_projects_can_be_archived_restored_and_deleted(self):
        project = self.service.create_project("Proyecto temporal")
        self.service.archive_project(project["id"], True)
        self.assertEqual([], self.repository.list_projects())
        self.assertEqual(project["id"], self.repository.list_projects(archived=True)[0]["id"])

        self.service.archive_project(project["id"], False)
        self.assertEqual(project["id"], self.repository.list_projects()[0]["id"])
        self.assertEqual([], self.repository.list_projects(archived=True))

        self.service.delete_project(project["id"])
        with self.assertRaises(KeyError):
            self.repository.get_project(project["id"])

    def test_repository_closes_runs_interrupted_by_a_service_restart(self):
        project = self.service.create_project("Proyecto interrumpido")
        run_id = self.repository.start_run(
            project["id"],
            "definition",
            "definition.main",
            {"progress": 72, "step": "consolidating"},
        )

        recovered = self.repository.recover_interrupted_runs()
        run = self.repository.get_run(run_id)

        self.assertEqual(1, recovered)
        self.assertEqual("failed", run["status"])
        self.assertIn("reinicio", run["error_message"])
        self.assertIsNotNone(run["finished_at"])

    def test_pasted_text_is_a_traceable_source_without_a_template(self):
        project = self.service.create_project("Proyecto abierto")
        source = self.service.ingest_text(
            project["id"],
            "Correo informal del cliente",
            "Hola, necesitamos ordenar los pedidos porque hoy los anotamos en mensajes y a veces se pierden.",
            "email",
        )
        preview = self.service.preview_source(project["id"], source["id"])
        self.assertEqual("email", source["source_kind"])
        self.assertEqual("email", preview["source_kind"])
        self.assertIn("hoy los anotamos en mensajes", preview["text"])
        self.assertGreater(preview["fragment_count"], 0)
        self.assertTrue(self.vector_store.upsert_calls)

    def test_definition_analysis_visits_every_fragment_in_multiple_batches(self):
        fragments = [
            Fragment(f"SRC-{index:03d}-F001", f"SRC-{index:03d}", f"fuente-{index}.txt", "Texto", "Dato " + ("x" * 55))
            for index in range(1, 7)
        ]
        agent = ProjectDefinitionAgent(self.client, batch_character_limit=90)
        analysis = agent.analyze("Proyecto genérico", "", fragments)
        batch_prompts = [prompt for prompt in self.client.prompts if "Extrae hallazgos" in prompt]
        combined = "\n".join(batch_prompts)

        self.assertEqual(6, analysis["coverage"]["fragment_count"])
        self.assertEqual(6, analysis["coverage"]["batch_count"])
        self.assertEqual(6, len(batch_prompts))
        for fragment in fragments:
            self.assertIn(fragment.fragment_id, combined)

    def test_definition_summary_consolidation_is_local_and_preserves_citations(self):
        client = FakeDeepSeekClient()
        agent = ProjectDefinitionAgent(client, max_workers=2)
        summaries = [
            {
                "findings": [
                    {
                        "dimension": "scope",
                        "statement": "Registrar y dar seguimiento a solicitudes.",
                        "source_fragments": [f"SRC-00{index + 1}-F001"],
                    }
                ],
                "uncertainties": [
                    {
                        "dimension": "known_conflicts",
                        "description": f"Decisión pendiente {index + 1}.",
                        "source_fragments": [f"SRC-00{index + 1}-F001"],
                    }
                ],
            }
            for index in range(2)
        ]
        progress = []

        compressed = agent._compress_summaries(
            "Proyecto grande",
            "soporte",
            summaries,
            progress_callback=lambda percent, message, step: progress.append(
                (percent, message, step)
            ),
        )

        self.assertEqual(1, len(compressed))
        self.assertEqual(1, len(compressed[0]["findings"]))
        self.assertEqual(
            ["SRC-001-F001", "SRC-002-F001"],
            compressed[0]["findings"][0]["source_fragments"],
        )
        self.assertEqual(2, len(compressed[0]["uncertainties"]))
        self.assertEqual([], client.prompts)
        self.assertTrue(any(step == "consolidating" for _, _, step in progress))

    def test_service_wires_optional_reranker_into_hybrid_retrieval(self):
        marker = object()
        service = ProjectApplicationService(
            self.repository, self.vector_store, Path(self.temporary.name), self.client, reranker=marker
        )
        retriever = service._retriever("project", [])
        self.assertIs(marker, retriever.reranker)

    def test_generation_uses_and_records_independent_type_budgets(self):
        project = self.service.create_project("Mesa de ayuda", domain="soporte")
        self.service.ingest(
            project["id"],
            "fuente.txt",
            b"El operador registra solicitudes y consulta su estado. El sistema conserva su historial.",
            "text/plain",
        )
        self.service.analyze_definition(project["id"])
        for question in self.repository.list_questions(project["id"]):
            if question["required"]:
                self.repository.save_answer(project["id"], question["question_key"], "Respuesta confirmada.")
        self.service.confirm_definition(project["id"])

        self.service.generate_artifacts(
            project["id"], limits_by_type={"RF": 2, "RNF": 3, "HU": 4}
        )

        generation_prompts = [
            prompt for prompt in self.client.prompts if "Tarea exclusiva del agente" in prompt
        ]
        self.assertIn("El valor 2 es un presupuesto máximo", generation_prompts[0])
        self.assertIn("El valor 3 es un presupuesto máximo", generation_prompts[1])
        self.assertIn("El valor 4 es un presupuesto máximo", generation_prompts[2])
        run = self.repository.latest_run(project["id"])
        self.assertEqual({"RF": 2, "RNF": 3, "HU": 4}, run["parameters"]["generation_limits"])
        self.assertEqual("evidence-budget-v1", run["parameters"]["generation_budget_method"])

    def test_reconfirming_definition_requires_explicit_reset_and_clears_generation(self):
        project = self.service.create_project("Mesa de ayuda", domain="soporte")
        self.service.ingest(
            project["id"],
            "fuente.txt",
            b"El operador registra solicitudes y consulta su estado. El sistema conserva su historial.",
            "text/plain",
        )
        self.service.analyze_definition(project["id"])
        for question in self.repository.list_questions(project["id"]):
            if question["required"]:
                self.repository.save_answer(project["id"], question["question_key"], "Respuesta confirmada.")
        self.service.confirm_definition(project["id"])
        self.service.generate_artifacts(project["id"], limit_per_type=3)
        self.assertTrue(self.repository.list_artifacts(project["id"]))

        with self.assertRaisesRegex(ValueError, "reset_generation"):
            self.service.confirm_definition(project["id"])

        self.service.confirm_definition(project["id"], reset_generation=True)
        self.assertEqual([], self.repository.list_artifacts(project["id"]))
        self.assertIsNone(self.repository.latest_validation_report(project["id"]))
        self.assertIsNone(self.repository.latest_run(project["id"]))
        refreshed = self.repository.get_project(project["id"])
        self.assertTrue(refreshed["definition_confirmed"])
        self.assertEqual("ready_to_generate", refreshed["status"])

    def test_manual_reclassification_rekeys_artifact_and_updates_relations(self):
        project = self.service.create_project("Mesa de ayuda", domain="soporte")
        self.service.ingest(
            project["id"],
            "fuente.txt",
            b"El operador registra solicitudes y consulta su estado. El sistema conserva su historial.",
            "text/plain",
        )
        self.service.analyze_definition(project["id"])
        for question in self.repository.list_questions(project["id"]):
            if question["required"]:
                self.repository.save_answer(project["id"], question["question_key"], "Respuesta confirmada.")
        self.service.confirm_definition(project["id"])
        self.service.generate_artifacts(project["id"], limit_per_type=3)
        artifacts = self.repository.list_artifacts(project["id"])
        rf = next(item for item in artifacts if item["artifact_type"] == "RF")

        updated = self.service.save_manual_revision(
            rf["id"],
            {
                **rf,
                "artifact_type": "RNF",
                "status": "propuesto",
            },
        )

        self.assertEqual("RNF", updated["artifact_type"])
        self.assertEqual("RNF-002", updated["artifact_key"])
        hu = next(
            item
            for item in self.repository.list_artifacts(project["id"])
            if item["artifact_type"] == "HU"
        )
        self.assertEqual(["RNF-002"], hu["related_artifacts"])
        self.assertEqual("reference_rekey", self.repository.list_versions(hu["id"])[0]["change_origin"])

    def test_revision_decision_and_artifact_version_are_persisted_together(self):
        project = self.service.create_project("Mesa de ayuda", domain="soporte")
        project_id = project["id"]
        original = Artifact.from_dict({"title": "Registro", "description": "Registrar la solicitud."}, "RF", 1)
        revised = Artifact.from_dict({"title": "Registro trazable", "description": "Conservar el identificador."}, "RF", 1)
        self.repository.save_artifacts(project_id, [original])
        stored = self.repository.list_artifacts(project_id)[0]
        artifact_id = stored["id"]
        first = self.repository.create_revision_proposal(project_id, artifact_id, revised, "Aclarar identificador")
        accepted = self.service.decide_revision_proposal(first["id"], accept=True)
        self.assertEqual("accepted", accepted["status"])
        updated = self.repository.get_artifact(artifact_id)
        self.assertEqual(stored["version"] + 1, updated["version"])
        self.assertEqual(revised.title, updated["title"])

        second = self.repository.create_revision_proposal(project_id, artifact_id, original, "Segunda propuesta")
        rejected = self.service.decide_revision_proposal(second["id"], accept=False)
        self.assertEqual("rejected", rejected["status"])
        self.assertEqual(updated["version"], self.repository.get_artifact(artifact_id)["version"])

        third = self.repository.create_revision_proposal(project_id, artifact_id, original, "Prueba de reversión")
        with self.repository.connection() as connection:
            connection.execute("""
                CREATE TRIGGER fail_artifact_update BEFORE UPDATE ON artifacts
                BEGIN SELECT RAISE(ABORT, 'Fallo controlado'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.service.decide_revision_proposal(third["id"], accept=True)
        self.assertEqual("pending", self.repository.get_revision_proposal(third["id"])["status"])
        self.assertEqual(updated["version"], self.repository.get_artifact(artifact_id)["version"])

    def test_bulk_approval_updates_every_artifact_and_preserves_history(self):
        project = self.service.create_project("Mesa de ayuda", domain="soporte")
        self.service.ingest(
            project["id"],
            "fuente.txt",
            b"El operador registra solicitudes y consulta su estado. El sistema conserva su historial.",
            "text/plain",
        )
        self.service.analyze_definition(project["id"])
        for question in self.repository.list_questions(project["id"]):
            if question["required"]:
                self.repository.save_answer(project["id"], question["question_key"], "Respuesta confirmada.")
        self.service.confirm_definition(project["id"])
        self.service.generate_artifacts(project["id"], limit_per_type=3)

        result = self.service.approve_all_artifacts(project["id"])

        self.assertEqual(3, result["approved_count"])
        self.assertEqual(3, result["total_count"])
        self.assertTrue(all(item["status"] == "aceptado" for item in result["artifacts"]))
        for artifact in result["artifacts"]:
            versions = self.repository.list_versions(artifact["id"])
            self.assertEqual("bulk_approval", versions[0]["change_origin"])
            self.assertEqual("aceptado", versions[0]["snapshot"]["status"])

        second = self.service.approve_all_artifacts(project["id"])
        self.assertEqual(0, second["approved_count"])

    def test_bulk_priority_update_versions_only_changes_and_preserves_status(self):
        project = self.service.create_project("Mesa de ayuda", domain="soporte")
        self.service.ingest(
            project["id"],
            "fuente.txt",
            b"El operador registra solicitudes y consulta su estado. El sistema conserva su historial.",
            "text/plain",
        )
        self.service.analyze_definition(project["id"])
        for question in self.repository.list_questions(project["id"]):
            if question["required"]:
                self.repository.save_answer(
                    project["id"], question["question_key"], "Respuesta confirmada."
                )
        self.service.confirm_definition(project["id"])
        self.service.generate_artifacts(project["id"], limit_per_type=3)
        artifacts = self.repository.list_artifacts(project["id"])

        result = self.service.update_artifact_priorities(
            project["id"],
            [
                {"artifact_id": artifacts[0]["id"], "priority": "Alta"},
                {"artifact_id": artifacts[1]["id"], "priority": "Baja"},
            ],
        )

        self.assertEqual(2, result["changed_count"])
        updated = {item["id"]: item for item in result["artifacts"]}
        self.assertEqual("Alta", updated[artifacts[0]["id"]]["priority"])
        self.assertEqual("usuario", updated[artifacts[0]["id"]]["priority_source"])
        self.assertEqual("propuesto", updated[artifacts[0]["id"]]["status"])
        version = self.repository.list_versions(artifacts[0]["id"])[0]
        self.assertEqual("bulk_priority", version["change_origin"])

        unchanged = self.service.update_artifact_priorities(
            project["id"],
            [{"artifact_id": artifacts[0]["id"], "priority": "Alta"}],
        )
        self.assertEqual(0, unchanged["changed_count"])

if __name__ == "__main__":
    unittest.main()
