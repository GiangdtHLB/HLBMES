"""Tập hợp toàn bộ ORM model để metadata.create_all() nhìn thấy.

Mỗi nhóm file tương ứng một bounded context (tài liệu §6.2):
master, orders, recipes, batches, materials, quality, audit.
"""

from .audit import AuditLog
from .auth import User, UserSession
from .batches import BatchExecution
from .batch_pipeline import (
    BatchFilterLot,
    BatchFilterLotBatch,
    BatchFilterLotBatchDraw,
    BatchFilterLotSource,
    BatchFilterOrder,
    BatchFilterOrderSource,
    BatchPackLot,
    BatchPackLotMaterialUsage,
    BatchTank,
    BatchTankDailyReading,
    BatchTankLink,
    BatchTankProcessLog,
)
from .cip import CipEquipment, CipFormType, CipLink, CipRecord
from .brewing import OpsSetting
from .brewhouse_log import BrewhouseStepLog
from .energy import EnergyArea, EnergyGroup, EnergyReading
from .filling_log import FillingStatusLog
from .formula import Formula
from .historian import HistorianPoint
from .integration import ApiKey, SqlConnection, Webhook
from .maintenance import Calibration, Equipment, Incident, MaintenancePlan, SparePart
from .master import BeerType, FinishedProduct, Material, Product
from .materials import GenealogyEdge, MaterialLot, Supplier
from .metrics import OEERecord, ProcessReading
from .process import ChemicalUsage, YeastIssue, YeastLot
from .quality import Deviation, QualityResult, QualityResultHistory
from .recipes import Recipe, RecipeVersion, RecipeVersionParamItem, RecipeVersionQcItem
from .recipe_ext import BatchYieldActual, RecipeChange
from .signature import EBRSnapshot, Signature
from .warehouse import MaterialRequest, MaterialRequestLine, StockMovement
from .workorder import WorkOrder
from .materials_ext import BatchMaterialNotUsed, Dispense, DispenseLine, MaterialQcGroup
from .quality_ext import (
    CAPA,
    ProcessParameter,
    ProcessParameterGroup,
    ProcessParameterGroupItem,
    ProcessPhase,
    QCParameter,
    QCParameterGroup,
    QCParameterGroupItem,
    Sample,
    StageQcGroup,
)
from .oee_ext import DowntimeEvent, OeeCountEvent, OeeRejectEvent
from .ai_memory import AiConversation, AiMessage
from .jobs import Job
from .isa88 import BatchPhaseRun
from .scheduling import ScheduleSlot
from .wms import Case, Pallet, WmsLocation
from .lines import ProductionLine
from .packaging import PackagingMove, PackagingType
from .scada_mapping import ScadaEquipment, ScadaFieldMapping, ScadaStepLabel
from .integration_import import (  # noqa: F401
    IntegrationColumnMapping,
    IntegrationImportError,
    IntegrationImportFile,
    IntegrationImportRun,
    IntegrationMappingProfile,
)
from .custom_fields import CustomFieldDefinition, CustomFieldValue  # noqa: F401

__all__ = [
    "AuditLog",
    "BatchExecution",
    "BatchTank",
    "BatchTankLink",
    "BatchFilterLot",
    "BatchFilterLotBatch",
    "BatchFilterLotBatchDraw",
    "BatchFilterLotSource",
    "BatchFilterOrder",
    "BatchFilterOrderSource",
    "BatchPackLot",
    "BatchPackLotMaterialUsage",
    "BatchTankDailyReading",
    "BatchTankProcessLog",
    "CipEquipment",
    "CipFormType",
    "CipLink",
    "CipRecord",
    "OpsSetting",
    "EnergyArea",
    "EnergyGroup",
    "EnergyReading",
    "Formula",
    "Calibration",
    "Equipment",
    "Incident",
    "MaintenancePlan",
    "SparePart",
    "Material",
    "Product",
    "BeerType",
    "FinishedProduct",
    "GenealogyEdge",
    "MaterialLot",
    "Supplier",
    "OEERecord",
    "ProcessReading",
    "ChemicalUsage",
    "YeastIssue",
    "YeastLot",
    "Deviation",
    "QualityResult",
    "Recipe",
    "RecipeVersion",
    "RecipeVersionQcItem",
    "RecipeVersionParamItem",
    "BatchYieldActual",
    "RecipeChange",
    "StockMovement",
    "MaterialRequest",
    "MaterialRequestLine",
    "WorkOrder",
    "Dispense",
    "DispenseLine",
    "QCParameter",
    "QCParameterGroup",
    "QCParameterGroupItem",
    "ProcessParameter",
    "ProcessParameterGroup",
    "ProcessParameterGroupItem",
    "ProcessPhase",
    "MaterialQcGroup",
    "CAPA",
    "Sample",
    "StageQcGroup",
    "DowntimeEvent",
    "AiConversation",
    "AiMessage",
    "Job",
    "BatchPhaseRun",
    "ScheduleSlot",
    "WmsLocation",
    "Pallet",
    "Case",
    "ProductionLine",
    "PackagingType",
    "PackagingMove",
    "BrewhouseStepLog",
    "FillingStatusLog",
    "ScadaEquipment",
    "ScadaStepLabel",
    "ScadaFieldMapping",
]
