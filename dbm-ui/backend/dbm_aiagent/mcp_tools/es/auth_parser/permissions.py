# -*- coding: utf-8 -*-
"""
TencentBlueKing is pleased to support the open source community by making 蓝鲸智云-DB管理系统(BlueKing-BK-DBM) available.
Copyright (C) 2017-2023 THL A29 Limited, a Tencent company. All rights reserved.
Licensed under the MIT License (the "License"); you may not use this file except in compliance with the License.
You may obtain a copy of the License at https://opensource.org/licenses/MIT
Unless required by applicable law or agreed to in writing, software distributed under the License is distributed on
an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the License for the
specific language governing permissions and limitations under the License.
"""
import logging
from typing import List

from backend.db_meta.enums import ClusterType
from backend.dbm_aiagent.mcp_tools.es.impl.cluster_meta import list_es_clusters_by_ip
from backend.iam_app.dataclass import ResourceEnum
from backend.iam_app.dataclass.actions import ActionEnum
from backend.iam_app.handlers.drf_perm.mcp import McpBizManageOrDbaPermission
from backend.iam_app.handlers.permission import Permission

logger = logging.getLogger("root")


def _dedup_ips(raw_ips) -> List[str]:
    """规范化入参 IP：兼容单个字符串、去空白、去重并保持顺序"""
    if not raw_ips:
        return []
    if not isinstance(raw_ips, list):
        raw_ips = [raw_ips]
    return list(dict.fromkeys(str(ip).strip() for ip in raw_ips if ip and str(ip).strip()))


def _visible_cluster_ids(request, cluster_ids: List[int]) -> set:
    """计算调用方对给定 ES 集群中【有查看权限】的子集

    这里不用 policy_query：V3 实现的 policy_query 是把对象当作业务资源逐个求值，
    传入集群 ID 会得出错误结论；必须为每个集群构造独立资源列表做批量鉴权。

    Returns:
        int 类型的 cluster id 集合，便于调用方直接做成员判断
    """
    if not cluster_ids:
        return set()

    action = ActionEnum.cluster_type_to_action(ClusterType.Es, action_key="VIEW")
    iam = Permission(request=request)
    cluster_ids = [int(cluster_id) for cluster_id in cluster_ids]

    try:
        # batch_create_instances 只查一次 Cluster 表并补齐 _bk_iam_path_，避免逐集群 DB 查询
        resources = ResourceEnum.ES.batch_create_instances([str(cluster_id) for cluster_id in cluster_ids])
        resources_list = [[resource] for resource in resources]
        permission_result = iam.batch_is_allowed(actions=[action], resources_list=resources_list)
        return {int(cluster_id) for cluster_id, perms in permission_result.items() if perms.get(action.id)}
    except Exception:  # pylint: disable=broad-except
        logger.exception("[es_cluster_by_ip] iam batch check failed, cluster_ids=%s", cluster_ids)
        return set()


def filter_es_clusters_by_ip(ips: List[str], bk_biz_id: int = None, request=None) -> dict:
    """按 IP 反查 ES 集群，并过滤掉调用方无查看权限的部分

    安全要求：调用方无权限的 IP 不能以「无权限」的形式返回，而是与「IP 不存在」合并为同一种说明，
    避免通过响应差异探测某个 IP 是否属于 ES 集群。因此：
        1. 先查出所有命中集群（不区分权限）；
        2. 计算有权限的集群子集，只保留这部分数据返回；
        3. 归属在无权限集群里的 IP，与真正未命中的 IP 合并进同一个 not_found_ips。

    全量结果只查一次，权限过滤在内存中完成：第二次查询没有信息增量，
    反而会因两次查询之间集群/实例变动导致 not_found_ips 出现偏差。
    """
    unique_ips = _dedup_ips(ips)
    if not unique_ips:
        return {"clusters": [], "not_found_ips": []}

    all_result = list_es_clusters_by_ip(ips=unique_ips, bk_biz_id=bk_biz_id)
    hit_cluster_ids = [cluster["cluster_id"] for cluster in all_result["clusters"]]
    allowed_cluster_ids = _visible_cluster_ids(request, hit_cluster_ids)

    clusters = [cluster for cluster in all_result["clusters"] if cluster["cluster_id"] in allowed_cluster_ids]

    # 在无权限集群中命中的 IP，对外表现必须与「IP 不存在」完全一致
    visible_ips = {inst["ip"] for cluster in clusters for inst in cluster["instances"]}
    not_found_ips = [ip for ip in unique_ips if ip not in visible_ips]

    return {"clusters": clusters, "not_found_ips": not_found_ips}


class EsClusterByIpPermission(McpBizManageOrDbaPermission):
    """按 IP 反查 ES 集群工具的准入鉴权

    规则与父类一致：传了 bk_biz_id 校验该业务 DB_MANAGE，未传则要求 DBA。
    额外增加 bk_biz_id 的合法性校验：本方法在 serializer 校验之前执行，
    若直接透传非法值，下游 int() 会抛 ValueError 变成 500。

    集群级过滤不在鉴权内完成（需要先按 IP 查出归属再逐集群鉴权），
    由 filter_es_clusters_by_ip 在视图层处理。
    """

    def has_permission(self, request, view):
        data = request.query_params if request.method == "GET" else request.data
        bk_biz_id = data.get("bk_biz_id") if data is not None else None

        # 空值等同于未传，走父类的 DBA 分支
        if bk_biz_id not in (None, ""):
            if not isinstance(bk_biz_id, (int, str)):
                return False
            if isinstance(bk_biz_id, str) and not bk_biz_id.strip().isdigit():
                return False

        return super().has_permission(request, view)
