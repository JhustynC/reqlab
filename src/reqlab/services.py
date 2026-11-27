from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from typing import Any, Callable

from .agents import ProjectDefinitionAgent, RevisionAgent, SpecializedGenerationAgent, CONTRACTS
from .documents import (
    DocumentExtractionService,
    TextSegmentationService,
    infer_source_kind,
    safe_filename,
)
from .generation_budget import (
    normalize_generation_limits,
    recommend_generation_budgets,
    validate_generation_limits,
)
from .jev_reranker import JevReranker
from .llm import DeepSeekClient
from .models import Artifact
from .semantic_validation import SemanticValidationService
from .settings import Settings
from .storage import SQLiteRepository
from .typesafe_client import DecisionClient
from .validation import TraceabilityConsistencyAgent
from .vector_store import ChromaProjectVectorStore, CrossEncoderReranker, HybridRetrievalAgent


class ProjectApplicationService:
    """Casos de uso de proyecto, ingesta, definición, generación y revisión."""

    def __init__(
        self,
        repository: SQLiteRepository,
        vector_store: ChromaProjectVectorStore,
        data_dir: str | Path,
        client: DeepSeekClient,
        settings: Settings | None = None,
        reranker: CrossEncoderReranker | None = None,
        semantic_client: DecisionClient | None = None,
    ):
        self.repository = repository
        self.vector_store = vector_store
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.client = client
        self.settings = settings
        self.reranker = reranker
        self._local_reranker = reranker
        self._jev_reranker: JevReranker | None = None
        self.semantic_client = semantic_client
        chunk_size = settings.chunk_size if settings else 1200
        chunk_overlap = settings.chunk_overlap if settings else 180
        self.extractor = DocumentExtractionService()
        self.segmenter = TextSegmentationService(chunk_size=chunk_size, overlap=chunk_overlap)
        self.definition_agent = ProjectDefinitionAgent(
            client,
            batch_character_limit=(
                settings.definition_batch_character_limit if settings else 18000
            ),
            max_workers=settings.definition_max_workers if settings else 3,
        )

    def create_project(self, name: str, description: str = "", domain: str = "") -> dict[str, Any]:
        if not name.strip():
            raise ValueError("El proyecto necesita un nombre.")
        project = self.repository.create_project(name, description, domain)
        self.repository.ensure_questions(project["id"], list(ProjectDefinitionAgent.CORE_QUESTIONS))
        return project

    def archive_project(self, project_id: str, archived: bool) -> dict[str, Any]:
        project = self.repository.get_project(project_id)
        if project["status"] == "generating":
            raise ValueError("No se puede archivar un proyecto mientras genera artefactos.")
        return self.repository.archive_project(project_id, archived)

    def delete_project(self, project_id: str) -> None:
        project = self.repository.get_project(project_id)
        if project["status"] == "generating":
            raise ValueError("No se puede eliminar un proyecto mientras genera artefactos.")
        self.vector_store.delete_project(project_id)
        self.repository.delete_project(project_id)
        project_folder = self._project_folder(project_id)
        if project_folder.exists():
            shutil.rmtree(project_folder)

    def ingest(
        self,
        project_id: str,
        filename: str,
        content: bytes,
        content_type: str = "",
        index_after: bool = True,
        source_kind: str | None = None,
    ) -> dict[str, Any]:
        extracted = self.extractor.extract(filename, content)
        resolved_source_kind = source_kind or infer_source_kind(filename, extracted.text)
        duplicate = self.repository.find_source_by_hash(project_id, extracted.sha256)
        if duplicate:
            raise ValueError(f"La fuente ya fue cargada como {duplicate['source_code']}: {duplicate['original_name']}")
        source_code = self.repository.next_source_code(project_id)
        project_folder = self.data_dir / "projects" / project_id / "sources"
        project_folder.mkdir(parents=True, exist_ok=True)
        stored_name = f"{source_code}_{uuid.uuid4().hex[:8]}_{safe_filename(filename)}"
        stored_path = project_folder / stored_name
        stored_path.write_bytes(content)
        source = self.repository.add_source(
            project_id,
            source_code,
            filename,
            str(stored_path),
            content_type,
            extracted.sha256,
            resolved_source_kind,
        )
        try:
            stale_definition_ids = [
                fragment.fragment_id
                for fragment in self.repository.list_fragments(project_id)
                if fragment.source_id == "USR-DEF"
            ]
            fragments = self.segmenter.segment(
                extracted.text, source_code, filename, source_kind=resolved_source_kind
            )
            if not fragments:
                raise ValueError("La segmentación no produjo fragmentos utilizables.")
            self.repository.replace_source_fragments(source, fragments)
            self.repository.invalidate_after_source_change(project_id)
            self.vector_store.delete_fragments(project_id, stale_definition_ids)
            self.repository.update_source_status(source["id"], "processed")
            if index_after:
                self.vector_store.upsert_fragments(project_id, fragments)
                self.repository.mark_project_sources_indexed(project_id)
            self.repository.update_project_status(project_id, "sources_ready")
        except Exception as error:
            self.repository.update_source_status(source["id"], "error", str(error))
            raise
        return self.repository.get_source(source["id"])

    def ingest_text(
        self,
        project_id: str,
        title: str,
        text: str,
        source_kind: str,
    ) -> dict[str, Any]:
        clean_title = title.strip()
        clean_text = text.strip()
        allowed_kinds = {"email", "interview", "meeting_notes", "conversation", "note", "other"}
        if source_kind not in allowed_kinds:
            raise ValueError("El tipo de fuente textual no es válido.")
        if len(clean_title) < 2:
            raise ValueError("La fuente necesita un título.")
        if len(clean_text) < 20:
            raise ValueError("El texto debe contener al menos 20 caracteres.")
        display_title = clean_title.replace("/", "-").replace("\\", "-").replace("\n", " ").replace("\r", " ")
        filename = f"{display_title}.txt"
        return self.ingest(
            project_id,
            filename,
            clean_text.encode("utf-8"),
            "text/plain; charset=utf-8",
            source_kind=source_kind,
        )

    def preview_source(self, project_id: str, source_id: str) -> dict[str, Any]:
        source = self.repository.get_project_source(project_id, source_id)
        stored_path = self._stored_source_path(project_id, source["stored_path"])
        if not stored_path.is_file():
            raise FileNotFoundError(f"No se encontró el archivo original de {source['original_name']}.")
        extracted = self.extractor.extract(source["original_name"], stored_path.read_bytes())
        return {
            "id": source["id"],
            "source_code": source["source_code"],
            "original_name": source["original_name"],
            "content_type": source["content_type"],
            "source_kind": source.get("source_kind", "document"),
            "text": extracted.text,
            "character_count": len(extracted.text),
            "fragment_count": len(
                self.repository.list_fragment_summaries(project_id, source["source_code"])
            ),
        }

    def delete_source(self, project_id: str, source_id: str) -> dict[str, Any]:
        project = self.repository.get_project(project_id)
        if project["status"] == "generating":
            raise ValueError("No se puede eliminar una fuente mientras se generan artefactos.")
        source = self.repository.get_project_source(project_id, source_id)
        stored_path = self._stored_source_path(project_id, source["stored_path"])
        source_fragment_ids = [
            fragment.fragment_id
            for fragment in self.repository.list_fragments(project_id)
            if fragment.source_id in {source["source_code"], "USR-DEF"}
        ]
        self.vector_store.delete_fragments(project_id, source_fragment_ids)
        deleted = self.repository.delete_source_and_invalidate(project_id, source_id)
        if stored_path.exists():
            stored_path.unlink()
        return deleted

    def reindex(self, project_id: str) -> None:
        fragments = self.repository.list_fragments(project_id)
        self.vector_store.index(project_id, fragments)

    def analyze_definition(
        self,
        project_id: str,
        progress_callback: Callable[[int, str, str], None] | None = None,
        run_id: str | None = None,
        resume_from_run_id: str | None = None,
    ) -> dict[str, Any]:
        project = self.repository.get_project(project_id)
        fragments = [
            fragment
            for fragment in self.repository.list_fragments(project_id)
            if fragment.source_id != "USR-DEF"
        ]
        if not fragments:
            raise ValueError("Primero debe cargar y procesar al menos una fuente.")
        cached_summaries: dict[str, dict[str, Any]] = {}
        if resume_from_run_id:
            for key, payload in self.repository.list_run_checkpoints(
                resume_from_run_id
            ).items():
                if key.startswith("definition_batch:") and isinstance(
                    payload.get("summary"), dict
                ):
                    cached_summaries[key.split(":", 1)[1]] = payload["summary"]

        def save_batch(signature: str, summary: dict[str, Any]) -> None:
            if run_id:
                self.repository.save_run_checkpoint(
                    run_id,
                    f"definition_batch:{signature}",
                    {"signature": signature, "summary": summary},
                )

        analysis = self.definition_agent.analyze(
            project["name"],
            project["domain"],
            fragments,
            maximum_questions=(self.settings.definition_max_questions if self.settings else 10),
            progress_callback=progress_callback,
            existing_batch_summaries=cached_summaries,
            batch_result_callback=save_batch,
        )
        self.repository.replace_definition_analysis(
            project_id, list(ProjectDefinitionAgent.CORE_QUESTIONS), analysis
        )
        return analysis

    def confirm_definition(
        self, project_id: str, reset_generation: bool = False
    ) -> dict[str, Any]:
        questions = self.repository.list_questions(project_id)
        provisional = self.repository.get_profile(project_id)
        stored_profile = provisional.get("profile", {}) if provisional else {}
        if not provisional or not (
            "provisional_profile" in stored_profile or "analysis_coverage" in stored_profile
        ):
            raise ValueError("Primero debe analizar el corpus y revisar la interpretación provisional.")
        missing = [item["question"] for item in questions if item["required"] and not item["answer"].strip()]
        if missing:
            raise ValueError(f"Faltan {len(missing)} respuestas obligatorias antes de confirmar la definición.")
        existing_artifacts = self.repository.list_artifacts(project_id)
        if existing_artifacts and not reset_generation:
            raise ValueError(
                "Este proyecto ya contiene artefactos generados. Confirme explícitamente "
                "reset_generation para eliminar la generación, sus versiones y observaciones antes de continuar."
            )
        profile = {
            "project_goal": self._definition_value(questions, "DEF-OBJ", "project_goal"),
            "problem": self._definition_value(questions, "DEF-PROBLEM", "problem"),
            "actors": self._definition_value(questions, "DEF-ACTORS", "actors"),
            "scope": self._definition_value(questions, "DEF-SCOPE", "scope"),
            "out_of_scope": self._definition_value(questions, "DEF-OUT", "out_of_scope"),
            "business_and_legal_constraints": self._definition_value(
                questions, "DEF-RULES", "business_and_legal_constraints"
            ),
            "quality_expectations": self._definition_value(
                questions, "DEF-QUALITY", "quality_expectations"
            ),
            "known_conflicts": self._definition_value(
                questions, "DEF-CONFLICTS", "known_conflicts"
            ),
            "resolved_questions": [
                {"question_key": item["question_key"], "question": item["question"], "answer": item["answer"]}
                for item in questions
            ],
            "pending_questions": [],
            "analysis_coverage": stored_profile.get(
                "coverage", stored_profile.get("analysis_coverage", {})
            ),
        }
        previous_definition_ids = [
            fragment.fragment_id
            for fragment in self.repository.list_fragments(project_id)
            if fragment.source_id == "USR-DEF"
        ]
        definition_fragments = self.repository.upsert_definition_fragments(project_id, questions)
        if existing_artifacts:
            self.repository.reset_generation_results(project_id)
        self.repository.save_profile(project_id, profile, confirmed=True)
        self.vector_store.delete_fragments(project_id, previous_definition_ids)
        self.vector_store.upsert_fragments(project_id, definition_fragments)
        return profile

    def generate_artifacts(
        self,
        project_id: str,
        limit_per_type: int | None = None,
        run_id: str | None = None,
        progress_callback: Callable[[int, str, str], None] | None = None,
        limits_by_type: dict[str, int] | None = None,
        resume_from_run_id: str | None = None,
    ) -> dict[str, Any]:
        project = self.repository.get_project(project_id)
        if not project["definition_confirmed"]:
            raise ValueError("La ficha de definición debe confirmarse antes de generar artefactos.")
        fragments = self.repository.list_fragments(project_id)
        if not fragments:
            raise ValueError("El proyecto no contiene fragmentos indexados.")
        limits = normalize_generation_limits(limits_by_type, fallback=limit_per_type or 12)
        recommendations = recommend_generation_budgets(fragments)
        if limits_by_type is not None:
            limits = validate_generation_limits(limits, recommendations)
        if not self.vector_store.has_project(project_id):
            # Migración segura al espacio del modelo de embeddings configurado.
            self.vector_store.upsert_fragments(project_id, fragments)
        reranking = self.reranking_configuration()
        if run_id:
            captured = (
                self.repository.get_run(run_id)["parameters"]
                .get("experimental_config", {})
                .get("reranker", {})
            )
            if captured.get("provider") in {"local", "jev"} and isinstance(captured.get("enabled"), bool):
                reranking.update({"enabled": captured["enabled"], "provider": captured["provider"],
                                  "model": captured.get("model", reranking["model"])})
        retriever = self._retriever(project_id, fragments, reranking)
        artifacts: list[Artifact] = []
        retrieval_log: dict[str, list[dict[str, Any]]] = {}
        telemetry_log: dict[str, dict[str, Any]] = {}
        parent_run = run_id or self.repository.start_run(
            project_id,
            "generation",
            "orchestrator.main",
            self.run_parameters(limits, recommendations),
        )
        progress = progress_callback or (lambda _percent, _message, _step: None)
        self.repository.update_project_status(project_id, "generating")
        prior_checkpoints = (
            self.repository.list_run_checkpoints(resume_from_run_id)
            if resume_from_run_id
            else {}
        )
        try:
            progress(8, "Preparando la recuperación híbrida", "retrieval")
            for position, artifact_type in enumerate(("RF", "RNF", "HU"), start=1):
                contract = CONTRACTS[artifact_type]
                checkpoint_key = f"generation_agent:{artifact_type}"
                checkpoint = prior_checkpoints.get(checkpoint_key)
                progress(
                    15 + (position - 1) * 24,
                    (
                        f"Reutilizando {artifact_type} ya completados"
                        if checkpoint
                        else f"Ejecutando {contract.agent_id}"
                    ),
                    f"generating_{artifact_type.lower()}",
                )
                if checkpoint:
                    restored = [
                        Artifact.from_dict(item, artifact_type, index)
                        for index, item in enumerate(checkpoint.get("artifacts", []), start=1)
                    ]
                    artifacts.extend(restored)
                    retrieval_log[artifact_type] = list(checkpoint.get("retrieval", []))
                    telemetry_log[artifact_type] = dict(checkpoint.get("telemetry", {})) | {
                        "reused": True,
                        "reused_from_run_id": resume_from_run_id,
                    }
                    missing_restored = [
                        artifact
                        for artifact in restored
                        if not self.repository.get_artifact_by_key(
                            project_id, artifact.artifact_id
                        )
                    ]
                    if missing_restored:
                        self.repository.save_artifacts(
                            project_id,
                            missing_restored,
                            change_origin="generation_resume",
                            update_project_status=False,
                        )
                    self.repository.save_run_checkpoint(
                        parent_run,
                        checkpoint_key,
                        checkpoint | {"reused_from_run_id": resume_from_run_id},
                    )
                    continue
                child_parameters = self.run_parameters(limits, recommendations, artifact_type)
                child_parameters["parent_run_id"] = parent_run
                if "experimental_config" in child_parameters:
                    child_parameters["experimental_config"]["reranker"] = {
                        key: reranking[key] for key in ("enabled", "provider", "model")
                    }
                child_run_id = self.repository.start_run(
                    project_id,
                    "generation",
                    contract.agent_id,
                    child_parameters,
                )
                if hasattr(self.client, "reset_telemetry"):
                    self.client.reset_telemetry()
                if isinstance(retriever.reranker, JevReranker):
                    retriever.reranker.reset_telemetry()
                telemetry_before = (
                    self.client.get_last_telemetry()
                    if hasattr(self.client, "get_last_telemetry") else {}
                )
                try:
                    agent = SpecializedGenerationAgent(
                        contract,
                        retriever,
                        self.client,
                        project["name"],
                        project["domain"],
                        retrieval_top_k=self.settings.retrieval_top_k if self.settings else 24,
                    )
                    # Se inyectan los artefactos ya generados para asegurar coherencia y evitar redundancias cross-type
                    generated, evidence = agent.generate(
                        limit=limits[artifact_type], existing_artifacts=list(artifacts)
                    )
                    artifacts.extend(generated)
                    score_name = "reranker_score" if reranking["enabled"] else "rrf_score"
                    retrieval_log[artifact_type] = [
                        {"fragment_id": fragment.fragment_id, score_name: round(score, 8)}
                        for fragment, score in evidence
                    ]
                    agent_metrics = getattr(agent, "last_telemetry", {}) or {}
                    if isinstance(retriever.reranker, JevReranker):
                        agent_metrics["jev"] = retriever.reranker.get_last_telemetry()
                    telemetry_log[artifact_type] = agent_metrics
                    self.repository.save_artifacts(
                        project_id,
                        generated,
                        change_origin="generation_checkpoint",
                        update_project_status=False,
                    )
                    self.repository.save_run_checkpoint(
                        parent_run,
                        checkpoint_key,
                        {
                            "artifact_type": artifact_type,
                            "requested_limit": limits[artifact_type],
                            "generated_count": len(generated),
                            "artifacts": [artifact.to_dict() for artifact in generated],
                            "retrieval": retrieval_log[artifact_type],
                            "telemetry": agent_metrics,
                        },
                    )
                    self.repository.finish_run(child_run_id, "completed", metrics=agent_metrics)
                except Exception as error:
                    failure_metrics = (
                        self.client.get_last_telemetry()
                        if hasattr(self.client, "get_last_telemetry")
                        else None
                    )
                    failure_metrics = dict(failure_metrics or {})
                    if failure_metrics == telemetry_before:
                        failure_metrics = {}
                    if isinstance(retriever.reranker, JevReranker):
                        failure_metrics["jev"] = retriever.reranker.get_last_telemetry()
                    self.repository.finish_run(
                        child_run_id, "failed", str(error), metrics=failure_metrics
                    )
                    raise
            progress(88, "Validando trazabilidad y consistencia", "validation")
            report = TraceabilityConsistencyAgent(
                duplicate_threshold=self.settings.duplicate_threshold if self.settings else 0.72,
                cross_type_duplicate_threshold=(
                    self.settings.cross_type_duplicate_threshold if self.settings else 0.55
                ),
            ).validate(artifacts, fragments)
            self.repository.save_artifacts(project_id, artifacts)
            self.repository.save_validation_report(project_id, report)
            progress(100, "Artefactos disponibles para revisión", "completed")

            # Métricas agregadas para el parent run
            executed_telemetry = [
                item for item in telemetry_log.values() if not item.get("reused")
            ]
            total_latency = sum(item.get("latency_ms", 0.0) for item in executed_telemetry)
            total_tokens = sum(item.get("total_tokens", 0) or 0 for item in executed_telemetry)
            jev_tokens = sum(
                (item.get("jev") or {}).get("total_tokens", 0) or 0
                for item in executed_telemetry
            )
            total_attempts = sum(item.get("attempts", 1) for item in executed_telemetry)
            generated_counts = {
                artifact_type: sum(1 for artifact in artifacts if artifact.artifact_type == artifact_type)
                for artifact_type in ("RF", "RNF", "HU")
            }
            summary_metrics = {
                "total_latency_ms": round(total_latency, 2),
                "total_tokens": total_tokens or None,
                "jev_tokens": jev_tokens or None,
                "total_attempts": total_attempts,
                "generated_counts": generated_counts,
                "budget_saturation": {
                    artifact_type: generated_counts[artifact_type] >= limits[artifact_type]
                    for artifact_type in generated_counts
                },
                "generation_limits": limits,
                "completed_types": list(telemetry_log),
                "resumed_from_run_id": resume_from_run_id,
                "resumable": False,
                "agents": telemetry_log,
            }
            self.repository.finish_run(parent_run, "completed", metrics=summary_metrics)
            return {
                "artifacts": artifacts,
                "validation": report,
                "retrieval": retrieval_log,
                "telemetry": summary_metrics,
            }
        except Exception as error:
            generated_counts = {
                artifact_type: sum(
                    1 for artifact in artifacts if artifact.artifact_type == artifact_type
                )
                for artifact_type in ("RF", "RNF", "HU")
            }
            self.repository.finish_run(
                parent_run,
                "failed",
                str(error),
                metrics={
                    "generated_counts": generated_counts,
                    "generation_limits": limits,
                    "completed_types": list(telemetry_log),
                    "resumed_from_run_id": resume_from_run_id,
                    "resumable": bool(telemetry_log),
                    "agents": telemetry_log,
                },
            )
            self.repository.update_project_status(project_id, "ready_to_generate")
            raise

    def propose_revision(self, project_id: str, artifact_id: str, instruction: str) -> Artifact:
        if not instruction.strip():
            raise ValueError("Indique qué desea mejorar en el artefacto.")
        fragments = self.repository.list_fragments(project_id)
        retriever = self._retriever(project_id, fragments)
        artifact = self.repository.get_artifact(artifact_id)
        run_id = self.repository.start_run(project_id, "revision", "revision.main")
        if hasattr(self.client, "reset_telemetry"):
            self.client.reset_telemetry()
        previous_llm = self.client.get_last_telemetry() if hasattr(self.client, "get_last_telemetry") else {}
        if isinstance(retriever.reranker, JevReranker):
            retriever.reranker.reset_telemetry()
        try:
            proposal = RevisionAgent(self.client, retriever).propose(artifact, instruction)
            status = "completed"
            return proposal
        except Exception:
            status = "failed"
            raise
        finally:
            current_llm = self.client.get_last_telemetry() if hasattr(self.client, "get_last_telemetry") else {}
            metrics = dict(current_llm) if current_llm != previous_llm else {}
            if isinstance(retriever.reranker, JevReranker):
                metrics["jev"] = retriever.reranker.get_last_telemetry()
            self.repository.finish_run(run_id, status, metrics=metrics)

    def accept_revision(
        self, artifact_id: str, proposal: Artifact, instruction: str, *, proposal_id: str | None = None
    ) -> dict[str, Any]:
        updated = self.repository.update_artifact(
            artifact_id, proposal, "ai_revision", instruction, accepted_proposal_id=proposal_id,
        )
        self._refresh_validation(updated["project_id"])
        return self.repository.get_artifact(artifact_id)

    def create_revision_proposal(self, project_id: str, artifact_id: str, instruction: str) -> dict[str, Any]:
        proposal = self.propose_revision(project_id, artifact_id, instruction)
        return self.repository.create_revision_proposal(project_id, artifact_id, proposal, instruction)

    def decide_revision_proposal(self, proposal_id: str, accept: bool) -> dict[str, Any]:
        proposal = self.repository.get_revision_proposal(proposal_id)
        if proposal["status"] != "pending":
            raise ValueError("La propuesta ya fue decidida.")
        if accept:
            current = self.repository.get_artifact(proposal["artifact_id"])
            artifact = Artifact.from_dict(proposal["proposal"], current["artifact_type"], 1)
            self.accept_revision(current["id"], artifact, proposal["instruction"], proposal_id=proposal_id)
            return self.repository.get_revision_proposal(proposal_id)
        return self.repository.decide_revision_proposal(proposal_id, "rejected")

    def save_manual_revision(self, artifact_id: str, values: dict[str, Any]) -> dict[str, Any]:
        current = self.repository.get_artifact(artifact_id)
        target_type = str(values.get("artifact_type") or current["artifact_type"])
        if target_type not in {"RF", "RNF", "HU"}:
            raise ValueError("El tipo de artefacto debe ser RF, RNF o HU.")
        requested_priority = str(values.get("priority", current["priority"]))
        artifact = Artifact(
            artifact_id=current["artifact_key"],
            artifact_type=target_type,
            title=str(values.get("title", current["title"])).strip(),
            description=str(values.get("description", current["description"])).strip(),
            priority=requested_priority,
            source_fragments=list(values.get("source_fragments", current["source_fragments"])),
            status=str(values.get("status", current["status"])),
            acceptance_criteria=list(values.get("acceptance_criteria", current["acceptance_criteria"])),
            related_artifacts=list(
                current.get("related_artifacts", [])
                if values.get("related_artifacts") is None
                else values["related_artifacts"]
            ),
            verification_criteria=list(
                values.get("verification_criteria", current.get("verification_criteria", []))
            ),
            ears_pattern=str(values.get("ears_pattern", current.get("ears_pattern", "No determinado"))),
            quality_category=str(values.get("quality_category", current.get("quality_category", ""))),
            metric=str(values.get("metric", current.get("metric", ""))),
            unit=str(values.get("unit", current.get("unit", ""))),
            target=str(values.get("target", current.get("target", ""))),
            verification_method=str(
                values.get("verification_method", current.get("verification_method", ""))
            ),
            priority_source=(
                "no_definida"
                if requested_priority == "No definida"
                else "usuario"
            ),
            rationale=str(values.get("rationale", current.get("rationale", ""))),
        )
        origin = (
            "manual_reclassification"
            if target_type != current["artifact_type"]
            else "manual_revision"
        )
        updated = self.repository.update_artifact(artifact_id, artifact, origin)
        self._refresh_validation(updated["project_id"])
        return self.repository.get_artifact(artifact_id)

    def approve_all_artifacts(self, project_id: str) -> dict[str, Any]:
        self.repository.get_project(project_id)
        artifacts = self.repository.list_artifacts(project_id)
        if not artifacts:
            raise ValueError("El proyecto todavía no tiene artefactos para aprobar.")
        approved_count = self.repository.approve_all_artifacts(project_id)
        self._refresh_validation(project_id)
        return {
            "approved_count": approved_count,
            "total_count": len(artifacts),
            "artifacts": self.repository.list_artifacts(project_id),
        }

    def update_artifact_priorities(
        self, project_id: str, updates: list[dict[str, str]]
    ) -> dict[str, Any]:
        self.repository.get_project(project_id)
        if not updates:
            raise ValueError("Seleccione al menos una prioridad para guardar.")
        identifiers = [item["artifact_id"] for item in updates]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("Un artefacto no puede aparecer más de una vez en la actualización.")
        allowed = {"Alta", "Media", "Baja", "No definida"}
        if any(item["priority"] not in allowed for item in updates):
            raise ValueError("Existe una prioridad no permitida.")
        changed_count = self.repository.update_artifact_priorities(project_id, updates)
        if changed_count:
            self._refresh_validation(project_id)
        return {
            "changed_count": changed_count,
            "total_count": len(self.repository.list_artifacts(project_id)),
            "artifacts": self.repository.list_artifacts(project_id),
        }

    def _refresh_validation(self, project_id: str) -> None:
        artifacts = [
            Artifact.from_dict(item | {"artifact_id": item["artifact_key"]}, item["artifact_type"], index)
            for index, item in enumerate(self.repository.list_artifacts(project_id), start=1)
        ]
        report = TraceabilityConsistencyAgent(
            duplicate_threshold=self.settings.duplicate_threshold if self.settings else 0.72,
            cross_type_duplicate_threshold=(
                self.settings.cross_type_duplicate_threshold if self.settings else 0.55
            ),
        ).validate(artifacts, self.repository.list_fragments(project_id))
        self.repository.save_validation_report(project_id, report)

    def run_semantic_validation(
        self, project_id: str, run_id: str | None = None
    ) -> dict[str, Any]:
        """Ejecuta el piloto en modo shadow sin mutar artefactos ni aprobaciones."""
        self.repository.get_project(project_id)
        artifacts = self.repository.list_artifacts(project_id)
        if not artifacts:
            raise ValueError("El proyecto todavía no tiene artefactos para validar.")
        validator = self._semantic_validator(require_enabled=True)
        active_run = run_id or self.repository.start_run(
            project_id,
            "semantic_validation",
            "semantic.validator",
            {
                "mode": validator.mode,
                "model": validator.client.model,
                "prompt_version": validator.prompt_version,
                "confidence_threshold": validator.confidence_threshold,
            },
        )
        try:
            self.repository.update_run_progress(
                active_run, 10, "Preparando artefactos y evidencia", "preparing"
            )
            fragments = self.repository.list_fragments(project_id)
            report = validator.evaluate_project(project_id, artifacts, fragments)
            report_id = self.repository.save_semantic_validation_report(
                project_id,
                report["input_snapshot_hash"],
                report,
                active_run,
            )
            self.repository.update_run_progress(
                active_run, 100, "Validación semántica disponible", "completed"
            )
            run_status = "failed" if report["technical_status"] == "failed" else "completed"
            self.repository.finish_run(active_run, run_status, metrics=report["summary"])
            return {"id": report_id, "run_id": active_run, "stale": False, "report": report}
        except Exception as error:
            self.repository.finish_run(active_run, "failed", str(error))
            raise

    def semantic_validation_status(self, project_id: str) -> dict[str, Any]:
        self.repository.get_project(project_id)
        enabled = bool(self.settings and self.settings.semantic_validation_enabled)
        configured = bool(self.semantic_client and self.semantic_client.configured)
        latest = self.repository.latest_semantic_validation_report(project_id)
        stale = None
        if latest:
            validator = self._semantic_validator(require_enabled=False)
            current_hash = validator.snapshot_hash(
                self.repository.list_artifacts(project_id),
                self.repository.list_fragments(project_id),
            )
            stale = latest["input_snapshot_hash"] != current_hash
            latest = latest | {"stale": stale}
        return {
            "enabled": enabled,
            "configured": configured,
            "mode": self.settings.semantic_validation_mode if self.settings else "shadow",
            "latest": latest,
            "latest_run": self.repository.latest_run(project_id, "semantic.validator"),
        }

    def _semantic_validator(self, *, require_enabled: bool) -> SemanticValidationService:
        if not self.settings or not self.semantic_client:
            raise ValueError("El componente de validación semántica no está configurado.")
        if require_enabled and not self.settings.semantic_validation_enabled:
            raise ValueError(
                "La validación semántica está desactivada. Configure SEMANTIC_VALIDATION_ENABLED=True."
            )
        if require_enabled and not self.semantic_client.configured:
            raise ValueError(
                "La validación semántica está activada, pero TYPESAFE_API_KEY no está configurada."
            )
        return SemanticValidationService(
            self.semantic_client,
            enabled=self.settings.semantic_validation_enabled,
            mode=self.settings.semantic_validation_mode,
            prompt_version=self.settings.semantic_prompt_version,
            confidence_threshold=self.settings.semantic_confidence_threshold,
        )

    def reranking_configuration(self) -> dict[str, Any]:
        preference = self.repository.get_reranking_preference()
        enabled = preference["enabled"] if preference is not None else bool(
            self.reranker is not None or (self.settings and self.settings.reranker_enabled)
        )
        provider = preference["provider"] if preference is not None else (self.settings.reranker_provider if self.settings else "local")
        return {
            "enabled": enabled,
            "provider": provider,
            "model": (
                self.settings.jev_model if self.settings and provider == "jev"
                else self.settings.reranker_model if self.settings else "local"
            ),
            "jev_available": bool(self.settings and self.settings.typesafe_api_key),
        }

    def _active_reranker(self, configuration: dict[str, Any]):
        if not configuration["enabled"]:
            return None
        if configuration["provider"] == "jev":
            if not configuration["jev_available"]:
                raise RuntimeError("Jev requiere OPENROUTER_API_KEY en .env.")
            if self._jev_reranker is None:
                self._jev_reranker = JevReranker(
                    self.settings.typesafe_api_key,
                    self.settings.jev_model,
                    f"{self.settings.typesafe_base_url}{self.settings.typesafe_endpoint_path}",
                )
            return self._jev_reranker
        if self._local_reranker is None:
            self._local_reranker = CrossEncoderReranker(configuration["model"])
        return self._local_reranker

    def _retriever(
        self, project_id: str, fragments: list, configuration: dict[str, Any] | None = None
    ) -> HybridRetrievalAgent:
        configuration = configuration or self.reranking_configuration()
        return HybridRetrievalAgent(
            project_id,
            fragments,
            self.vector_store,
            lexical_weight=self.settings.rrf_lexical_weight if self.settings else 0.45,
            semantic_weight=self.settings.rrf_semantic_weight if self.settings else 0.55,
            reranker=self._active_reranker(configuration),
        )

    def generation_recommendations(self, project_id: str) -> dict[str, Any]:
        project = self.repository.get_project(project_id)
        if not project["definition_confirmed"]:
            raise ValueError("La definición del proyecto debe estar confirmada.")
        return recommend_generation_budgets(self.repository.list_fragments(project_id))

    def run_parameters(
        self,
        limits_by_type: dict[str, int] | int,
        recommendations: dict[str, Any] | None = None,
        active_artifact_type: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(limits_by_type, int):
            limits = normalize_generation_limits(fallback=limits_by_type)
        else:
            limits = normalize_generation_limits(limits_by_type)
        parameters: dict[str, Any] = {
            "model": self.client.model,
            "generation_limits": limits,
            "generation_budget_method": (recommendations or {}).get("method_version"),
            "generation_budget_recommendations": recommendations,
            "retrieval": "hybrid_rrf",
            "generation_order": ["RF", "RNF", "HU"],
            "agent_retrieval_queries": {
                artifact_type: contract.retrieval_query
                for artifact_type, contract in CONTRACTS.items()
            },
        }
        if len(set(limits.values())) == 1:
            parameters["limit_per_type"] = next(iter(limits.values()))
        if active_artifact_type:
            parameters["active_artifact_type"] = active_artifact_type
            parameters["active_limit"] = limits[active_artifact_type]
        if self.settings:
            snapshot = self.settings.experimental_snapshot()
            configuration = self.reranking_configuration()
            snapshot["reranker"] = {
                "enabled": configuration["enabled"],
                "provider": configuration["provider"],
                "model": configuration["model"],
            }
            parameters["experimental_config"] = snapshot
        return parameters

    @staticmethod
    def _answer(questions: list[dict[str, Any]], key: str) -> str:
        return next((item["answer"] for item in questions if item["question_key"] == key), "")

    @classmethod
    def _definition_value(
        cls, questions: list[dict[str, Any]], key: str, dimension: str
    ) -> str:
        base = cls._answer(questions, key).strip()
        clarifications = [
            f"{item['question']} {item['answer'].strip()}"
            for item in questions
            if item.get("origin") == "dynamic"
            and item.get("dimension") == dimension
            and item.get("answer", "").strip()
        ]
        if not clarifications:
            return base
        suffix = "\n".join(f"- {value}" for value in clarifications)
        return f"{base}\nAclaraciones confirmadas:\n{suffix}".strip()

    def _project_folder(self, project_id: str) -> Path:
        projects_root = (self.data_dir / "projects").resolve()
        project_folder = (projects_root / project_id).resolve()
        if project_folder.parent != projects_root:
            raise RuntimeError("La ruta del proyecto no pertenece al directorio de datos.")
        return project_folder

    def _stored_source_path(self, project_id: str, stored_path: str) -> Path:
        sources_folder = (self._project_folder(project_id) / "sources").resolve()
        candidate = Path(stored_path).resolve()
        if candidate.parent != sources_folder:
            raise RuntimeError("La ruta de la fuente no pertenece al proyecto.")
        return candidate


def project_export_payload(repository: SQLiteRepository, project_id: str) -> dict[str, Any]:
    project = repository.get_project(project_id)
    return {
        "project": {
            "id": project["id"],
            "name": project["name"],
            "description": project["description"],
            "domain": project["domain"],
            "status": project["status"],
        },
        "profile": (repository.get_profile(project_id) or {}).get("profile", {}),
        "sources": [
            {key: item[key] for key in ("source_code", "original_name", "content_type", "source_kind", "sha256", "status")}
            for item in repository.list_sources(project_id)
        ],
        "fragments": [fragment.__dict__ for fragment in repository.list_fragments(project_id)],
        "artifacts": [
            {key: item[key] for key in (
                "artifact_key", "artifact_type", "title", "description", "priority",
                "priority_source", "source_fragments", "status", "acceptance_criteria",
                "related_artifacts", "verification_criteria", "ears_pattern",
                "quality_category", "metric", "unit", "target", "verification_method",
                "rationale", "validation", "version",
            )}
            for item in repository.list_artifacts(project_id)
        ],
        "validation": (repository.latest_validation_report(project_id) or {}).get("report", {}),
        "generation_run": repository.latest_run(project_id),
    }


def project_export_json(repository: SQLiteRepository, project_id: str) -> bytes:
    return json.dumps(project_export_payload(repository, project_id), ensure_ascii=False, indent=2).encode("utf-8")
