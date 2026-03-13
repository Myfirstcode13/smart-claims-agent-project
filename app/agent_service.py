"""
SmartClaims - Agent Orchestration Service
==========================================
v2.x - Manual function call handling for custom tools
Manages Foundry agent lifecycle, file uploads, and tool routing.
"""
"""
SmartClaims - Agent Orchestration Service
==========================================
Handles:
- File uploads
- Agent creation
- Tool routing
- Chat interactions
- Chart extraction from Code Interpreter
"""

import os
import json
import csv
from pathlib import Path
from dotenv import load_dotenv
from azure.identity import DefaultAzureCredential
from azure.ai.projects import AIProjectClient
from azure.ai.projects.models import (
    PromptAgentDefinition,
    FileSearchTool,
    CodeInterpreterTool,
    CodeInterpreterContainerAuto,
)

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

# --------------------------------------------------
# Output folder for charts
# --------------------------------------------------
OUTPUT_DIR = Path("outputs")
OUTPUT_DIR.mkdir(exist_ok=True)

# --------------------------------------------------
# Custom Function Schemas
# --------------------------------------------------
CUSTOM_FUNCTION_SCHEMAS = [
    {
        "type": "function",
        "name": "get_claim_status",
        "description": "Look up claim status from uploaded CSV data by claim ID.",
        "parameters": {
            "type": "object",
            "properties": {
                "claim_id": {
                    "type": "string",
                    "description": "Claim ID in CLM-XXXX format"
                }
            },
            "required": ["claim_id"]
        }
    },
    {
        "type": "function",
        "name": "calculate_fraud_risk",
        "description": "Calculate fraud risk score for a new claim.",
        "parameters": {
            "type": "object",
            "properties": {
                "incident_type": {"type": "string"},
                "claim_amount": {"type": "number"},
                "region": {"type": "string"},
                "days_since_policy_start": {"type": "integer"}
            },
            "required": [
                "incident_type",
                "claim_amount",
                "region",
                "days_since_policy_start"
            ]
        }
    },
]


class AgentService:

    def __init__(self):

        self.endpoint = os.environ["PROJECT_ENDPOINT"]
        self.model = os.environ["MODEL_DEPLOYMENT_NAME"]

        self.project_client = AIProjectClient(
            endpoint=self.endpoint,
            credential=DefaultAzureCredential(),
        )

        self.openai_client = self.project_client.get_openai_client()

        self.vector_store_id = None
        self.csv_file_id = None
        self.agent = None
        self.conversation_id = None

        self.claims_data = []

        self.function_map = {
            "get_claim_status": self._get_claim_status,
            "calculate_fraud_risk": self._calculate_fraud_risk,
        }

    # --------------------------------------------------
    # Extract images from Code Interpreter sandbox
    # --------------------------------------------------
    def _extract_images(self, response):

        images = []

        try:
            for item in response.output:

                if hasattr(item, "content"):

                    for block in item.content:

                        if hasattr(block, "annotations"):

                            for ann in block.annotations:

                                if hasattr(ann, "container_id"):

                                    container_id = ann.container_id
                                    file_id = ann.file_id

                                    content = self.openai_client.containers.files.content.retrieve(
                                        container_id=container_id,
                                        file_id=file_id,
                                    )

                                    file_path = OUTPUT_DIR / f"{file_id}.png"

                                    with open(file_path, "wb") as f:
                                        f.write(content.read())

                                    images.append(f"/outputs/{file_id}.png")

        except Exception:
            pass

        return images

    # --------------------------------------------------
    # Upload files
    # --------------------------------------------------
    def upload_files(self, file_paths):

        csv_ids = []
        results = []

        if not self.vector_store_id:
            vs = self.openai_client.vector_stores.create(
                name="SmartClaims-UserDocs"
            )
            self.vector_store_id = vs.id

        for item in file_paths:

            fpath = item["path"]
            fname = item["filename"]
            ftype = item["type"]

            if ftype == "csv":

                f = self.openai_client.files.create(
                    purpose="assistants",
                    file=open(fpath, "rb"),
                )

                csv_ids.append(f.id)
                self.csv_file_id = f.id

                with open(fpath, "r", encoding="utf-8") as csvf:
                    self.claims_data = list(csv.DictReader(csvf))

                results.append({
                    "file": fname,
                    "type": "csv",
                    "records": len(self.claims_data)
                })

            elif ftype == "doc":

                f = self.openai_client.vector_stores.files.upload_and_poll(
                    vector_store_id=self.vector_store_id,
                    file=open(fpath, "rb"),
                )

                results.append({
                    "file": fname,
                    "type": "doc",
                })

        self._create_agent(csv_ids)

        conv = self.openai_client.conversations.create()
        self.conversation_id = conv.id

        return {
            "status": "ok",
            "files": results,
            "conversation_id": self.conversation_id,
        }

    # --------------------------------------------------
    # Create Agent
    # --------------------------------------------------
    def _create_agent(self, csv_file_ids):

        tools = []

        if csv_file_ids:
            tools.append(
                CodeInterpreterTool(
                    container=CodeInterpreterContainerAuto(
                        file_ids=csv_file_ids
                    )
                )
            )

        if self.vector_store_id:
            tools.append(
                FileSearchTool(vector_store_ids=[self.vector_store_id])
            )

        tools.extend(CUSTOM_FUNCTION_SCHEMAS)

        try:
            self.project_client.agents.delete("smartclaims-webapp")
        except Exception:
            pass

        self.agent = self.project_client.agents.create_version(
            agent_name="smartclaims-webapp",
            definition=PromptAgentDefinition(
                model=self.model,
                instructions=(
                    "You are SmartClaims AI. "
                    "Use File Search for policy questions. "
                    "Use Code Interpreter for CSV analysis and charts. "
                    "Use functions for claim lookup and fraud scoring."
                ),
                tools=tools,
            ),
        )

    # --------------------------------------------------
    # Chat
    # --------------------------------------------------
    def chat(self, message):

        if not self.agent:
            return "Please upload files first."

        if not self.conversation_id:
            conv = self.openai_client.conversations.create()
            self.conversation_id = conv.id

        try:

            response = self.openai_client.responses.create(
                conversation=self.conversation_id,
                extra_body={
                    "agent_reference": {
                        "name": self.agent.name,
                        "version": self.agent.version,
                        "type": "agent_reference",
                    }
                },
                input=message,
            )

            for _ in range(10):

                function_calls = [
                    item for item in response.output
                    if item.type == "function_call"
                ]

                if not function_calls:

                    images = self._extract_images(response)

                    if images:
                        image_html = "\n".join(
                            [f"<img src='{img}' width='650'>" for img in images]
                        )
                        return f"{response.output_text}\n\n{image_html}"

                    return response.output_text

                tool_outputs = []

                for fc in function_calls:

                    if fc.name in self.function_map:

                        func = self.function_map[fc.name]

                        try:
                            args = json.loads(fc.arguments)
                            result = func(**args)
                        except Exception as e:
                            result = json.dumps({"error": str(e)})

                        tool_outputs.append({
                            "type": "function_call_output",
                            "call_id": fc.call_id,
                            "output": result,
                        })

                if not tool_outputs:
                    return response.output_text

                response = self.openai_client.responses.create(
                    conversation=self.conversation_id,
                    extra_body={
                        "agent_reference": {
                            "name": self.agent.name,
                            "version": self.agent.version,
                            "type": "agent_reference",
                        }
                    },
                    input=tool_outputs,
                )

            return response.output_text

        except Exception as e:
            return f"Error: {str(e)}"

    # --------------------------------------------------
    # Claim lookup
    # --------------------------------------------------
    def _get_claim_status(self, claim_id):

        for row in self.claims_data:
            if row.get("claim_id") == claim_id:
                return json.dumps(row, indent=2)

        return json.dumps({"error": f"Claim '{claim_id}' not found"})

    # --------------------------------------------------
    # Fraud Risk
    # --------------------------------------------------
    def _calculate_fraud_risk(
        self,
        incident_type,
        claim_amount,
        region,
        days_since_policy_start,
    ):

        base = 0.15

        if claim_amount > 100000:
            base += 0.15
        elif claim_amount > 50000:
            base += 0.08

        if days_since_policy_start < 90:
            base += 0.10

        score = max(0, min(1, round(base, 2)))

        level = "HIGH" if score >= 0.5 else "MEDIUM" if score >= 0.3 else "LOW"

        return json.dumps({"score": score, "level": level})

    # --------------------------------------------------
    # Cleanup
    # --------------------------------------------------
    def cleanup(self):

        try:
            self.project_client.agents.delete("smartclaims-webapp")
        except Exception:
            pass

        if self.vector_store_id:
            try:
                self.openai_client.vector_stores.delete(self.vector_store_id)
            except Exception:
                pass