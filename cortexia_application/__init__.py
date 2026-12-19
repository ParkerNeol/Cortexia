# cortexia_application — 知识运用引擎（脑-手闭环的脑）
#
# 包含模块:
#   application_chain.py   — 运用链生成器 (Spec A.3)
#   execution_tracker.py   — 执行追踪器   (Spec A.4)
#   result_solidifier.py   — 结果固化器   (Spec A.5)

from cortexia_application.application_chain import (
    Step,
    StepChain,
    Branch,
    Solution,
    DiagnosisTree,
    AdversarialPro,
    AdversarialCon,
    AdversarialFusion,
    DecisionMatrix,
    Component,
    CrossCloudCreation,
    step_chain_from_dict,
    diagnosis_tree_from_dict,
    decision_matrix_from_dict,
    cross_cloud_creation_from_dict,
    step_chain_to_dict,
)

from cortexia_application.execution_tracker import ExecutionTracker

from cortexia_application.result_solidifier import (
    ExperienceAtom,
    SolidificationResult,
    ResultSolidifier,
)
