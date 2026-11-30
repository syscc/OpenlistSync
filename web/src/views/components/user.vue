<script setup>
import { ref, computed } from "vue";
import { logout, editPwd, updateUserName } from "@/api/user";
import { useAppStore } from "@/store/useAppStore";
import { useRouter } from "vue-router";
import { ElMessage } from "element-plus";
import { useI18n } from "vue-i18n";
import { ChevronDown, KeyRound, LogOut, UserRound, Pencil } from "@lucide/vue";

const appStore = useAppStore();
const router = useRouter();
const { t } = useI18n();

const doLogout = () => {
  logout().finally(() => {
    appStore.set("user", null);
    router.replace("/login");
  });
};

const form = ref({
  oldPasswd: "",
  passwd: "",
  passwd2: "",
});
const formRef = ref();
const loading = ref(false);
const dialogShow = ref(false);
const renameShow = ref(false);
const renameLoading = ref(false);
const userName = ref("");
const showRename = () => { userName.value = appStore.user?.userName || ""; renameShow.value = true; };
const renameUser = async () => {
  const value = userName.value.trim();
  if (!value || renameLoading.value) return;
  renameLoading.value = true;
  try {
    const response = await updateUserName(value);
    appStore.set("user", response.data);
    renameShow.value = false;
    ElMessage.success(t("user.renameSuccess"));
  } finally { renameLoading.value = false; }
};

const validatePass2 = (rule, value, callback) => {
  if (value == "" || value == null) {
    callback(new Error(t("user.newPasswd2Rule")));
  } else if (value !== form.value.passwd) {
    callback(new Error(t("user.newPasswd2Error")));
  } else {
    callback();
  }
};

const rules = computed(() => ({
  oldPasswd: [
    {
      required: true,
      message: t("user.oldPasswdRule"),
      trigger: ["blur", "change"],
    },
  ],
  passwd: [
    {
      required: true,
      message: t("user.newPasswdRule"),
      trigger: ["blur", "change"],
    },
  ],
  passwd2: [
    {
      validator: validatePass2,
      trigger: ["blur", "change"],
    },
  ],
}));

const showPut = () => {
  form.value = {
    oldPasswd: "",
    passwd: "",
    passwd2: "",
  };
  dialogShow.value = true;
};

const closePut = () => {
  formRef.value?.clearValidate();
  dialogShow.value = false;
};

const submit = () => {
  formRef.value.validate((valid) => {
    if (!valid) return;
    loading.value = true;
    editPwd({
      oldPasswd: form.value.oldPasswd,
      passwd: form.value.passwd,
    })
      .then((res) => {
        ElMessage({
          message: res.msg || t("user.success"),
          type: "success",
        });
        closePut();
      })
      .finally(() => {
        loading.value = false;
      });
  });
};
</script>

<template>
  <div class="header-user-box">
    <el-dropdown v-if="$store.user" trigger="click">
      <button class="header-user" type="button" :aria-label="$store.user.userName">
        <UserRound :size="18" :stroke-width="1.75" aria-hidden="true" />
        <span class="username">{{ $store.user.userName }}</span>
        <ChevronDown class="chevron" :size="16" :stroke-width="1.75" aria-hidden="true" />
      </button>
      <template #dropdown>
        <el-dropdown-menu>
          <el-dropdown-item @click="showRename">
            <Pencil class="dropdown-icon" :size="16" aria-hidden="true" />
            {{ $t("user.rename") }}
          </el-dropdown-item>
          <el-dropdown-item @click="showPut">
            <KeyRound class="dropdown-icon" :size="16" :stroke-width="1.75" aria-hidden="true" />
            {{ $t("header.setPwd") }}
          </el-dropdown-item>
          <el-dropdown-item @click="doLogout">
            <LogOut class="dropdown-icon" :size="16" :stroke-width="1.75" aria-hidden="true" />
            {{ $t("header.logout") }}
          </el-dropdown-item>
        </el-dropdown-menu>
      </template>
    </el-dropdown>

    <el-dialog width="420px" :append-to-body="true" v-model="renameShow" :title="$t('user.rename')">
      <el-input v-model="userName" maxlength="64" autocomplete="username" @keyup.enter="renameUser" />
      <template #footer><el-button @click="renameShow = false">{{ $t("common.cancel") }}</el-button><el-button type="primary" :loading="renameLoading" :disabled="!userName.trim()" @click="renameUser">{{ $t("common.confirm") }}</el-button></template>
    </el-dialog>

    <el-dialog width="520px" :append-to-body="true" v-model="dialogShow" :title="$t('header.setPwd')">
      <el-form ref="formRef" :model="form" :rules="rules" label-width="120px">
        <el-form-item prop="oldPasswd" :label="$t('user.oldPasswdLabel')">
          <el-input type="password" show-password v-model="form.oldPasswd" :placeholder="$t('user.oldPasswd')" />
        </el-form-item>
        <el-form-item prop="passwd" :label="$t('user.newPasswdLabel')">
          <el-input type="password" show-password v-model="form.passwd" :placeholder="$t('user.newPasswd')" />
        </el-form-item>
        <el-form-item prop="passwd2" :label="$t('user.newPasswd2Label')">
          <el-input type="password" show-password v-model="form.passwd2" :placeholder="$t('user.newPasswd2')" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="closePut">{{ $t("common.cancel") }}</el-button>
        <el-button :loading="loading" type="primary" @click="submit">{{ $t("common.confirm") }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style lang="scss" scoped>
.header-user-box {
  display: flex;
  align-items: center;

  .header-user {
    min-height: 36px;
    padding: 0 10px;
    border: 0;
    border-radius: 10px;
    display: flex;
    align-items: center;
    color: var(--text-secondary);
    background: transparent;
    cursor: pointer;
    transition: background-color 160ms ease, color 160ms ease;

    &:hover {
      color: var(--text-primary);
      background-color: var(--surface-hover);
    }

    &:focus-visible {
      outline: 2px solid var(--active-color);
      outline-offset: 2px;
    }

    .username {
      margin: 0 7px;
      max-width: 160px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .chevron {
      opacity: 0.72;
    }
  }
}

.dropdown-icon {
  margin-right: 8px;
}

@media (max-width: 768px) {
  .header-user-box {
    .header-user {
      width: 36px;
      padding: 0;
      justify-content: center;

      .username {
        display: none;
      }

      .chevron {
        display: none;
      }
    }
  }
}

@media (prefers-reduced-motion: reduce) {
  .header-user-box .header-user {
    transition: none;
  }
}
</style>
