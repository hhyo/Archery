from django.utils.translation import gettext as _, pgettext_lazy
from rest_framework import ISO_8601, serializers
from rest_framework.utils import humanize_datetime
from sql.models import (
    Users,
    Instance,
    Tunnel,
    AliyunRdsConfig,
    CloudAccessKey,
    SqlWorkflow,
    SqlWorkflowContent,
    ResourceGroup,
    WorkflowAudit,
    WorkflowLog,
    QueryPrivilegesApply,
    ArchiveConfig,
)
from django.conf import settings
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from sql.engines import get_engine
from sql.utils.workflow_audit import Audit, get_auditor
from sql.utils.resource_group import user_instances
from common.utils.const import WorkflowType, WorkflowStatus
from common.config import SysConfig
import traceback
import logging
import re
from sql.offlinedownload import OffLineDownLoad

logger = logging.getLogger("default")


class ServerDateTimeField(serializers.DateTimeField):
    """Read and store times in the server's time zone.

    With USE_TZ = False, DRF converts a value with an offset to naive UTC, which
    is then read as server time. A value without an offset is already server time.
    """

    def enforce_timezone(self, value):
        if not settings.USE_TZ and timezone.is_aware(value):
            try:
                return timezone.make_naive(value, timezone.get_default_timezone())
            except OverflowError:
                self.fail("overflow")
        return super().enforce_timezone(value)


class UserSerializer(serializers.ModelSerializer):
    def create(self, validated_data):
        with transaction.atomic():
            extra_data = dict()
            for field in ("groups", "user_permissions", "resource_group"):
                if field in validated_data.keys():
                    extra_data[field] = validated_data.pop(field)
            user = Users(**validated_data)
            user.set_password(validated_data["password"])
            user.save()
            for field in extra_data.keys():
                getattr(user, field).set(extra_data[field])
            return user

    def validate_password(self, password):
        try:
            validate_password(password)
        except ValidationError as msg:
            raise serializers.ValidationError(msg)
        return password

    class Meta:
        model = Users
        fields = "__all__"
        extra_kwargs = {"password": {"write_only": True}, "display": {"required": True}}


class UserDetailSerializer(serializers.ModelSerializer):
    def update(self, instance, validated_data):
        for attr, value in validated_data.items():
            if attr == "password":
                instance.set_password(value)
            elif attr in ("groups", "user_permissions", "resource_group"):
                getattr(instance, attr).set(value)
            else:
                setattr(instance, attr, value)
        instance.save()
        return instance

    def validate_password(self, password):
        try:
            validate_password(password)
        except ValidationError as msg:
            raise serializers.ValidationError(msg)
        return password

    class Meta:
        model = Users
        fields = "__all__"
        extra_kwargs = {
            "password": {"write_only": True, "required": False},
            "username": {"required": False},
        }


class GroupSerializer(serializers.ModelSerializer):
    class Meta:
        model = Group
        fields = "__all__"


class ResourceGroupSerializer(serializers.ModelSerializer):
    class Meta:
        model = ResourceGroup
        fields = "__all__"


class UserAuthSerializer(serializers.Serializer):
    engineer = serializers.CharField(label=pgettext_lazy("API form", "用户名"))
    password = serializers.CharField(label=pgettext_lazy("API form", "密码"))


class TwoFASerializer(serializers.Serializer):
    engineer = serializers.CharField(label=pgettext_lazy("API form", "用户名"))
    enable = serializers.ChoiceField(
        choices=["true", "false"], label=pgettext_lazy("API form", "启用or禁用")
    )
    phone = serializers.CharField(
        required=False, label=pgettext_lazy("API form", "手机号码")
    )
    auth_type = serializers.ChoiceField(
        choices=["totp", "sms"],
        label=pgettext_lazy(
            "API form", "验证类型：totp-Google身份验证器，sms-短信验证码"
        ),
    )

    def validate(self, attrs):
        auth_type = attrs.get("auth_type")
        engineer = attrs.get("engineer")
        enable = attrs.get("enable")

        try:
            Users.objects.get(username=engineer)
        except Users.DoesNotExist:
            raise serializers.ValidationError({"errors": _("不存在该用户")})

        if auth_type == "sms" and enable == "true":
            if not attrs.get("phone"):
                raise serializers.ValidationError({"errors": _("缺少 phone")})

        return attrs


class TwoFAStateSerializer(serializers.Serializer):
    engineer = serializers.CharField(label=pgettext_lazy("API form", "用户名"))

    def validate(self, attrs):
        engineer = attrs.get("engineer")

        try:
            Users.objects.get(username=engineer)
        except Users.DoesNotExist:
            raise serializers.ValidationError({"errors": _("不存在该用户")})

        return attrs


class TwoFASaveSerializer(serializers.Serializer):
    engineer = serializers.CharField(label=pgettext_lazy("API form", "用户名"))
    key = serializers.CharField(required=False, label=pgettext_lazy("API form", "密钥"))
    phone = serializers.CharField(
        required=False, label=pgettext_lazy("API form", "手机号码")
    )
    auth_type = serializers.ChoiceField(
        choices=["disabled", "totp", "sms"],
        label=pgettext_lazy(
            "API form", "验证类型：disabled-关闭，totp-Google身份验证器，sms-短信验证码"
        ),
    )

    def validate(self, attrs):
        engineer = attrs.get("engineer")
        auth_type = attrs.get("auth_type")
        key = attrs.get("key")
        phone = attrs.get("phone")

        if auth_type == "sms":
            if not phone:
                raise serializers.ValidationError({"errors": _("缺少 phone")})

        if auth_type == "totp":
            if not key:
                raise serializers.ValidationError({"errors": _("缺少 key")})

        try:
            Users.objects.get(username=engineer)
        except Users.DoesNotExist:
            raise serializers.ValidationError({"errors": _("不存在该用户")})

        return attrs


class TwoFAVerifySerializer(serializers.Serializer):
    engineer = serializers.CharField(label=pgettext_lazy("API form", "用户名"))
    otp = serializers.IntegerField(label=pgettext_lazy("API form", "一次性密码/验证码"))
    key = serializers.CharField(required=False, label=pgettext_lazy("API form", "密钥"))
    phone = serializers.CharField(
        required=False, label=pgettext_lazy("API form", "手机号码")
    )
    auth_type = serializers.CharField(label=pgettext_lazy("API form", "验证方式"))

    def validate(self, attrs):
        engineer = attrs.get("engineer")
        auth_type = attrs.get("auth_type")

        if auth_type == "sms":
            if not attrs.get("phone"):
                raise serializers.ValidationError({"errors": _("缺少 phone")})

        try:
            Users.objects.get(username=engineer)
        except Users.DoesNotExist:
            raise serializers.ValidationError({"errors": _("不存在该用户")})

        return attrs


class InstanceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Instance
        fields = "__all__"
        extra_kwargs = {
            "password": {"write_only": True},
            "client_key": {"write_only": True},
            "client_cert": {"write_only": True},
        }


class InstanceDetailSerializer(serializers.ModelSerializer):
    class Meta:
        model = Instance
        fields = "__all__"
        extra_kwargs = {
            "password": {"write_only": True},
            "client_key": {"write_only": True},
            "client_cert": {"write_only": True},
            "instance_name": {"required": False},
            "type": {"required": False},
            "db_type": {"required": False},
            "host": {"required": False},
        }


class PublicInstanceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Instance
        fields = ["id", "instance_name", "db_type", "type"]
        read_only_fields = fields


class TunnelSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tunnel
        fields = "__all__"
        write_only_fields = ["password", "pkey", "pkey_password"]


class CloudAccessKeySerializer(serializers.ModelSerializer):
    class Meta:
        model = CloudAccessKey
        fields = "__all__"


class AliyunRdsSerializer(serializers.ModelSerializer):
    ak = CloudAccessKeySerializer()

    def create(self, validated_data):
        """创建包含accesskey的aliyunrds实例"""
        rds_data = validated_data.pop("ak")

        try:
            with transaction.atomic():
                ak = CloudAccessKey.objects.create(**rds_data)
                rds = AliyunRdsConfig.objects.create(ak=ak, **validated_data)
        except Exception as e:
            logger.error(f"创建AliyunRds报错，错误信息：{traceback.format_exc()}")
            raise serializers.ValidationError({"errors": str(e)})
        else:
            return rds

    class Meta:
        model = AliyunRdsConfig
        fields = ("id", "rds_dbinstanceid", "is_enable", "instance", "ak")


class QueryPrivilegesApplySerializer(serializers.ModelSerializer):
    class Meta:
        model = QueryPrivilegesApply
        fields = "__all__"


class ArchiveConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model = ArchiveConfig
        fields = "__all__"


class InstanceResourceSerializer(serializers.Serializer):
    instance_id = serializers.IntegerField(label=pgettext_lazy("API form", "实例id"))
    resource_type = serializers.ChoiceField(
        choices=["database", "schema", "table", "column", "server_info"],
        label=pgettext_lazy("API form", "资源类型"),
    )
    db_name = serializers.CharField(
        required=False, label=pgettext_lazy("API form", "数据库名")
    )
    schema_name = serializers.CharField(
        required=False, label=pgettext_lazy("API form", "schema名")
    )
    tb_name = serializers.CharField(
        required=False, label=pgettext_lazy("API form", "表名")
    )

    def validate(self, attrs):
        instance_id = attrs.get("instance_id")

        try:
            Instance.objects.get(id=instance_id)
        except Instance.DoesNotExist:
            raise serializers.ValidationError({"errors": _("不存在该实例")})

        return attrs


class InstanceResourceListSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    result = serializers.ListField()


class TableInstanceLookupSerializer(serializers.Serializer):
    table_name = serializers.CharField(
        label=pgettext_lazy("API form", "表名"), max_length=256
    )


class TableInstanceSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    db_type = serializers.CharField()
    db_name = serializers.CharField()
    table_name = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )


class LocatorFailureReasonSerializer(serializers.Serializer):
    instance_name = serializers.CharField()
    reason = serializers.CharField()


class LocatorExecutionSummarySerializer(serializers.Serializer):
    processed_instance_count = serializers.IntegerField()
    successful_instance_count = serializers.IntegerField()
    failed_instance_count = serializers.IntegerField()
    failure_reasons = LocatorFailureReasonSerializer(many=True)


class TableInstanceLookupResponseSerializer(serializers.Serializer):
    status = serializers.IntegerField()
    msg = serializers.CharField()
    count = serializers.IntegerField()
    data = TableInstanceSerializer(many=True)
    summary = LocatorExecutionSummarySerializer(required=False, allow_null=True)


class SqlQueryInstancesQuerySerializer(serializers.Serializer):
    type = serializers.CharField(required=False, allow_blank=True)
    db_type = serializers.ListField(
        child=serializers.CharField(), required=False, allow_empty=True
    )
    tag_codes = serializers.ListField(
        child=serializers.CharField(), required=False, allow_empty=True
    )


class SqlQueryResourceQuerySerializer(serializers.Serializer):
    instance_id = serializers.IntegerField(required=False)
    instance_name = serializers.CharField(required=False, allow_blank=True)
    resource_type = serializers.ChoiceField(
        choices=["database", "schema", "table", "column", "server_info"]
    )
    db_name = serializers.CharField(required=False, allow_blank=True)
    schema_name = serializers.CharField(required=False, allow_blank=True)
    tb_name = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        if not attrs.get("instance_id") and not attrs.get("instance_name"):
            raise serializers.ValidationError(
                _("instance_id 或 instance_name 必须提供一个")
            )
        resource_type = attrs.get("resource_type")
        if resource_type in ("table", "schema") and not attrs.get("db_name"):
            raise serializers.ValidationError(_("db_name 不能为空"))
        if resource_type == "column" and (
            not attrs.get("db_name") or not attrs.get("tb_name")
        ):
            raise serializers.ValidationError(_("column 查询需提供 db_name 和 tb_name"))
        return attrs


class SqlQueryDescribeTableSerializer(serializers.Serializer):
    instance_name = serializers.CharField()
    db_name = serializers.CharField()
    tb_name = serializers.CharField()
    schema_name = serializers.CharField(required=False, allow_blank=True, default="")


class SqlQueryExecuteSerializer(serializers.Serializer):
    instance_name = serializers.CharField()
    db_name = serializers.CharField()
    schema_name = serializers.CharField(required=False, allow_blank=True)
    tb_name = serializers.CharField(required=False, allow_blank=True)
    sql_content = serializers.CharField()
    limit_num = serializers.IntegerField(min_value=0, required=False, default=0)


class SqlQueryLogsQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(required=False, default=0, min_value=0)
    offset = serializers.IntegerField(required=False, default=0, min_value=0)
    search = serializers.CharField(required=False, allow_blank=True, default="")
    star = serializers.CharField(required=False, allow_blank=True, default="")
    query_log_id = serializers.IntegerField(required=False)
    start_date = serializers.CharField(required=False, allow_blank=True, default="")
    end_date = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_star(self, value):
        return str(value).lower() == "true"


class SqlQueryFavoriteSerializer(serializers.Serializer):
    query_log_id = serializers.IntegerField(min_value=1)
    star = serializers.CharField()
    alias = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_star(self, value):
        return str(value).lower() == "true"


class MqQueryJobCreateSerializer(serializers.Serializer):
    instance_id = serializers.IntegerField(required=False)
    instance_name = serializers.CharField(required=False, allow_blank=True)
    db_name = serializers.CharField(required=False, allow_blank=True, default="")
    sql_line = serializers.CharField()

    def validate(self, attrs):
        if not attrs.get("instance_id") and not attrs.get("instance_name"):
            raise serializers.ValidationError(
                "instance_id 或 instance_name 必须提供一个"
            )
        return attrs


class ExecuteCheckSerializer(serializers.Serializer):
    instance_id = serializers.IntegerField(label=pgettext_lazy("API form", "实例id"))
    db_name = serializers.CharField(
        label=pgettext_lazy("API form", "数据库名"),
        required=False,
        allow_blank=True,
    )
    full_sql = serializers.CharField(label=pgettext_lazy("API form", "SQL内容"))

    def validate_instance_id(self, instance_id):
        try:
            Instance.objects.get(pk=instance_id)
        except Instance.DoesNotExist:
            raise serializers.ValidationError(
                {"errors": _("不存在该实例：%(id)s") % {"id": instance_id}}
            )
        return instance_id

    def validate(self, attrs):
        instance = Instance.objects.get(pk=attrs["instance_id"])
        if instance.db_type != "iotdb" and not attrs.get("db_name"):
            raise serializers.ValidationError({"db_name": _("该字段不能为空。")})
        return attrs

    def get_instance(self):
        return Instance.objects.get(pk=self.validated_data["instance_id"])


class ExecuteCheckResultSerializer(serializers.Serializer):
    is_execute = serializers.BooleanField(read_only=True, default=False)
    checked = serializers.CharField(read_only=True)
    warning = serializers.CharField(read_only=True)
    error = serializers.CharField(read_only=True)
    warning_count = serializers.IntegerField(read_only=True)
    error_count = serializers.IntegerField(read_only=True)
    is_critical = serializers.BooleanField(read_only=True, default=False)
    syntax_type = serializers.IntegerField(read_only=True)
    rows = serializers.JSONField(read_only=True)
    column_list = serializers.JSONField(read_only=True)
    status = serializers.CharField(read_only=True)
    affected_rows = serializers.IntegerField(read_only=True)


class WorkflowSerializer(serializers.ModelSerializer):
    db_name = serializers.CharField(
        label=pgettext_lazy("API form", "数据库名"),
        required=False,
        allow_blank=True,
        default="",
        max_length=64,
    )
    serializer_field_mapping = {
        **serializers.ModelSerializer.serializer_field_mapping,
        models.DateTimeField: ServerDateTimeField,
    }

    def to_internal_value(self, data):
        if data.get("run_date_start") == "":
            data["run_date_start"] = None
        if data.get("run_date_end") == "":
            data["run_date_end"] = None
        return super().to_internal_value(data)

    @staticmethod
    def validate_group_id(group_id):
        try:
            ResourceGroup.objects.get(pk=group_id)
        except ResourceGroup.DoesNotExist:
            raise serializers.ValidationError(
                {"errors": _("不存在该资源组：%(id)s") % {"id": group_id}}
            )
        return group_id

    def validate(self, attrs):
        instance = attrs.get("instance")
        if (
            instance
            and not attrs.get("db_name")
            and (instance.db_type != "iotdb" or attrs.get("is_offline_export"))
        ):
            raise serializers.ValidationError({"db_name": _("该字段不能为空。")})
        return attrs

    class Meta:
        model = SqlWorkflow
        fields = "__all__"
        read_only_fields = [
            "status",
            "syntax_type",
            "audit_auth_groups",
            "engineer_display",
            "group_name",
            "finish_time",
            "is_manual",
        ]
        extra_kwargs = {
            "demand_url": {"required": False},
            "is_backup": {"required": False},
            "engineer": {"required": False},
        }


class SqlWorkflowDetailSerializer(serializers.ModelSerializer):
    audit_id = serializers.IntegerField(read_only=True, allow_null=True)
    workflow_id = serializers.IntegerField(source="id", read_only=True)
    instance_name = serializers.CharField(
        source="instance.instance_name", read_only=True
    )
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = SqlWorkflow
        fields = [
            "audit_id",
            "workflow_id",
            "id",
            "workflow_name",
            "demand_url",
            "group_id",
            "group_name",
            "instance",
            "instance_name",
            "db_name",
            "syntax_type",
            "is_backup",
            "engineer",
            "engineer_display",
            "status",
            "status_display",
            "audit_auth_groups",
            "run_date_start",
            "run_date_end",
            "create_time",
            "finish_time",
            "is_manual",
            "is_offline_export",
            "export_format",
            "file_name",
        ]
        read_only_fields = fields


class WorkflowContentSerializer(serializers.ModelSerializer):
    workflow = WorkflowSerializer()

    def create(self, validated_data):
        """使用原工单submit流程创建工单"""
        workflow_data = validated_data.pop("workflow")
        instance = workflow_data["instance"]
        sql_content = validated_data["sql_content"].strip()
        group = ResourceGroup.objects.get(pk=workflow_data["group_id"])
        engineer = workflow_data.get("engineer")
        # 选填字段，未传时按SQL上线工单处理
        is_offline_export = workflow_data.get("is_offline_export", 0)

        # 管理员可以指定提交人信息
        if self.context["request"].user.is_superuser and engineer:
            try:
                user = Users.objects.get(username=engineer)
            except Users.DoesNotExist:
                raise serializers.ValidationError(
                    {"errors": _("不存在用户：%(username)s") % {"username": engineer}}
                )
        # 提交人只能是自己
        else:
            user = self.context["request"].user

        # 验证提交用户的组权限（用户是否在该组、该组是否有指定实例）
        tag_codes = ["can_read"] if is_offline_export else ["can_write"]
        try:
            user_instances(user, tag_codes=tag_codes).get(id=instance.id)
        except instance.DoesNotExist:
            raise serializers.ValidationError({"errors": _("你所在组未关联该实例！")})

        # 再次交给engine进行检测，防止绕过
        try:
            check_engine = get_engine(instance=instance)
            sql_export = OffLineDownLoad()
            if is_offline_export:
                instance.sql_content = sql_content
                instance.selected_db_name = workflow_data["db_name"]
                check_result = sql_export.pre_count_check(workflow=instance)
            else:
                check_result = check_engine.execute_check(
                    db_name=workflow_data["db_name"], sql=sql_content
                )
        except Exception:
            logger.exception("提交工单检测失败")
            raise serializers.ValidationError(
                {"errors": _("提交工单检测失败，请联系管理员")}
            )

        # 未开启备份选项，并且engine支持备份，强制设置备份
        is_backup = (
            False if is_offline_export else workflow_data.get("is_backup", False)
        )
        sys_config = SysConfig()
        if not sys_config.get("enable_backup_switch") and check_engine.auto_backup:
            if not is_offline_export:
                is_backup = True

        workflow_data.update(
            status="workflow_manreviewing",
            is_backup=is_backup,
            is_manual=0,
            syntax_type=check_result.syntax_type,
            engineer=user.username,
            engineer_display=user.display,
            group_name=group.group_name,
            audit_auth_groups="",
        )
        try:
            with transaction.atomic():
                workflow = SqlWorkflow(**workflow_data)
                validated_data["review_content"] = check_result.json()
                workflow.save()
                workflow_content = SqlWorkflowContent.objects.create(
                    workflow=workflow, **validated_data
                )
                # 自动创建工作流
                auditor = get_auditor(workflow=workflow)
                auditor.create_audit()
        except Exception:
            logger.error(f"提交工单报错，错误信息：{traceback.format_exc()}")
            raise serializers.ValidationError(
                {"errors": _("提交工单失败，请联系管理员")}
            )
        # 有时候提交后自动审批通过, 在这里改写一下 workflow 状态
        if auditor.audit.current_status == WorkflowStatus.REJECTED:
            auditor.workflow.status = "workflow_autoreviewwrong"
        elif auditor.audit.current_status == WorkflowStatus.PASSED:
            auditor.workflow.status = "workflow_review_pass"
        auditor.workflow.save()
        return workflow_content

    class Meta:
        model = SqlWorkflowContent
        fields = (
            "id",
            "workflow_id",
            "workflow",
            "sql_content",
            "review_content",
            "execute_result",
        )
        read_only_fields = ["review_content", "execute_result"]


class AuditWorkflowSerializer(serializers.Serializer):
    engineer = serializers.CharField(label=pgettext_lazy("API form", "操作用户"))
    workflow_id = serializers.IntegerField(label=pgettext_lazy("API form", "工单id"))
    audit_remark = serializers.CharField(label=pgettext_lazy("API form", "审批备注"))
    workflow_type = serializers.ChoiceField(
        choices=WorkflowType.choices,
        label=pgettext_lazy(
            "API form", "工单类型：1-查询权限申请，2-SQL上线申请，3-数据归档申请"
        ),
    )
    audit_type = serializers.ChoiceField(
        choices=["pass", "cancel"], label=pgettext_lazy("API form", "审核类型")
    )

    def validate(self, attrs):
        engineer = attrs.get("engineer")
        workflow_id = attrs.get("workflow_id")
        workflow_type = attrs.get("workflow_type")

        try:
            Users.objects.get(username=engineer)
        except Users.DoesNotExist:
            raise serializers.ValidationError(
                {"errors": _("不存在该用户：%(username)s") % {"username": engineer}}
            )

        try:
            WorkflowAudit.objects.get(
                workflow_id=workflow_id, workflow_type=workflow_type
            )
        except WorkflowAudit.DoesNotExist:
            raise serializers.ValidationError({"errors": _("不存在该工单")})

        return attrs


class WorkflowAuditSerializer(serializers.Serializer):
    engineer = serializers.CharField(label=pgettext_lazy("API form", "操作用户"))

    def validate_engineer(self, engineer):
        try:
            Users.objects.get(username=engineer)
        except Users.DoesNotExist:
            raise serializers.ValidationError(
                {"errors": _("不存在该用户：%(username)s") % {"username": engineer}}
            )
        return engineer


class WorkflowAuditListSerializer(serializers.ModelSerializer):
    class Meta:
        model = WorkflowAudit
        exclude = [
            "group_id",
            "workflow_remark",
            "next_audit",
            "create_user",
            "sys_time",
        ]


class WorkflowLogSerializer(serializers.Serializer):
    workflow_id = serializers.IntegerField(label=pgettext_lazy("API form", "工单id"))
    workflow_type = serializers.ChoiceField(
        choices=[1, 2, 3],
        label=pgettext_lazy(
            "API form", "工单类型：1-查询权限申请，2-SQL上线申请，3-数据归档申请"
        ),
    )

    def validate(self, attrs):
        workflow_id = attrs.get("workflow_id")
        workflow_type = attrs.get("workflow_type")

        try:
            WorkflowAudit.objects.get(
                workflow_id=workflow_id, workflow_type=workflow_type
            )
        except WorkflowAudit.DoesNotExist:
            raise serializers.ValidationError({"errors": _("不存在该工单")})

        return attrs


class WorkflowLogListSerializer(serializers.ModelSerializer):
    class Meta:
        model = WorkflowLog
        fields = [
            "operation_type_desc",
            "operation_info",
            "operator_display",
            "operation_time",
        ]


class WorkflowStatusResponseSerializer(serializers.Serializer):
    status = serializers.CharField()
    msg = serializers.CharField(allow_blank=True)
    data = serializers.JSONField()


class WorkflowActionResultDataSerializer(serializers.Serializer):
    audit_id = serializers.IntegerField(allow_null=True)
    workflow_id = serializers.IntegerField()
    redirect_url = serializers.CharField()


class WorkflowActionResultSerializer(serializers.Serializer):
    status = serializers.IntegerField()
    msg = serializers.CharField()
    data = WorkflowActionResultDataSerializer()


class WorkflowContentResponseSerializer(serializers.Serializer):
    rows = serializers.ListField(child=serializers.DictField())


class WorkflowLogRowResponseSerializer(serializers.Serializer):
    operation_type_desc = serializers.CharField()
    operation_info = serializers.CharField()
    operator_display = serializers.CharField()
    operation_time = serializers.DateTimeField()


class WorkflowLogListResponseSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    rows = WorkflowLogRowResponseSerializer(many=True)


class ExecuteWorkflowSerializer(serializers.Serializer):
    engineer = serializers.CharField(
        required=False, label=pgettext_lazy("API form", "操作用户")
    )
    workflow_id = serializers.IntegerField(label=pgettext_lazy("API form", "工单id"))
    workflow_type = serializers.ChoiceField(
        choices=[2, 3],
        label=pgettext_lazy(
            "API form", "工单类型：1-查询权限申请，2-SQL上线申请，3-数据归档申请"
        ),
    )
    mode = serializers.ChoiceField(
        choices=["auto", "manual"],
        label=pgettext_lazy("API form", "执行模式：auto-线上执行，manual-已手动执行"),
        required=False,
    )

    def validate(self, attrs):
        engineer = attrs.get("engineer")
        workflow_id = attrs.get("workflow_id")
        workflow_type = attrs.get("workflow_type")
        mode = attrs.get("mode")

        # SQL上线工单的mode和engineer为必需字段
        if workflow_type == 2:
            if not mode:
                raise serializers.ValidationError({"errors": _("缺少 mode")})
            if not engineer:
                raise serializers.ValidationError({"errors": _("缺少 engineer")})

            try:
                Users.objects.get(username=engineer)
            except Users.DoesNotExist:
                raise serializers.ValidationError(
                    {"errors": _("不存在该用户：%(username)s") % {"username": engineer}}
                )

        try:
            WorkflowAudit.objects.get(
                workflow_id=workflow_id, workflow_type=workflow_type
            )
        except WorkflowAudit.DoesNotExist:
            raise serializers.ValidationError({"errors": _("不存在该工单")})

        return attrs


class WorkflowListRequestSerializer(serializers.Serializer):
    syntax_type = serializers.ListField(
        child=serializers.IntegerField(), required=False
    )
    navStatus = serializers.CharField(required=False, allow_blank=True)
    instance_id = serializers.IntegerField(required=False, allow_null=True)
    group_id = serializers.IntegerField(required=False, allow_null=True)
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    limit = serializers.IntegerField(required=False, min_value=0)
    offset = serializers.IntegerField(required=False, min_value=0)
    search = serializers.CharField(required=False, allow_blank=True)


class WorkflowRemarkSerializer(serializers.Serializer):
    audit_remark = serializers.CharField(required=False, allow_blank=True, default="")


class WorkflowTerminationSerializer(serializers.Serializer):
    cancel_remark = serializers.CharField(allow_blank=False, trim_whitespace=True)


class WorkflowRejectionSerializer(serializers.Serializer):
    reject_remark = serializers.CharField(allow_blank=False, trim_whitespace=True)


class WorkflowExecutionSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=["auto", "manual"])


class ScheduleTimeField(ServerDateTimeField):
    """Require hours and minutes, which ISO 8601 parsing would default to zero."""

    def to_internal_value(self, value):
        if isinstance(value, str) and not re.search(r"[T ]\d{1,2}:\d{1,2}", value):
            self.fail(
                "invalid", format=humanize_datetime.datetime_formats(self.input_formats)
            )
        return super().to_internal_value(value)


class WorkflowScheduleSerializer(serializers.Serializer):
    run_date = ScheduleTimeField(input_formats=["%Y-%m-%d %H:%M", ISO_8601])


class WorkflowExecutionWindowSerializer(serializers.Serializer):
    run_date_start = ServerDateTimeField(required=False, allow_null=True)
    run_date_end = ServerDateTimeField(required=False, allow_null=True)


class WorkflowOscSerializer(serializers.Serializer):
    sqlsha1 = serializers.CharField(allow_blank=False)
    command = serializers.ChoiceField(
        choices=["get", "kill", "pause", "resume"], allow_blank=False
    )
