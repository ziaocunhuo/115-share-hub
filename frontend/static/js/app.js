// app.js 一旦执行说明脚本没被拦截；挂载完成后再淡出启动层，避免内容闪一下
(function () {
    window.__hideBoot = function () {
        var b = document.getElementById('boot');
        if (!b) return;
        b.classList.add('boot-hide');
        setTimeout(function () { if (b.parentNode) b.parentNode.removeChild(b); }, 400);
    };
})();
const { createApp, ref, reactive, onMounted, computed } = Vue;
const { ElMessage, ElMessageBox } = ElementPlus;

const FOLD_KEY = '115hub_fold';
const foldDef = { quick: true, recent: false, strmMode: false, strmList: false, davSrv: true, davConn: false, aiCfg: false, aiCfgSettings: false, tmdbCfg: false, aiRun: false, login: false };

const app = createApp({
    setup() {
        // ---------- 基础 ----------
        const activeTab = ref('dashboard');
        const loading = ref(false);
        // 内嵌视频播放器：避免顶层跳转触发 115 CDN 的 Content-Disposition: attachment 强制下载
        const playerVisible = ref(false);
        const playerUrl = ref('');
        const playerTitle = ref('');
        const openPlayer = (title, url) => {
            playerTitle.value = title || '播放';
            playerUrl.value = url;
            playerVisible.value = true;
        };
        const closePlayer = () => {
            playerVisible.value = false;
            playerUrl.value = '';   // 清空 src 让浏览器停止加载/发声
        };
        const isMobile = ref(window.innerWidth < 768);
        window.addEventListener('resize', () => { isMobile.value = window.innerWidth < 768; });

        // ---------- 主题（白/夜切换，localStorage 持久化） ----------
        const themeDark = ref(document.documentElement.getAttribute('data-theme') === 'dark');
        const toggleTheme = () => {
            themeDark.value = !themeDark.value;
            if (themeDark.value) {
                document.documentElement.setAttribute('data-theme', 'dark');
                document.documentElement.classList.add('dark');
            } else {
                document.documentElement.removeAttribute('data-theme');
                document.documentElement.classList.remove('dark');
            }
            localStorage.setItem('115hub_theme', themeDark.value ? 'dark' : 'light');
        };

        // 折叠卡片（localStorage 持久化）
        const savedFold = JSON.parse(localStorage.getItem(FOLD_KEY) || '{}');
        const fold = reactive({ ...foldDef, ...savedFold });
        const toggleFold = (k) => {
            fold[k] = !fold[k];
            localStorage.setItem(FOLD_KEY, JSON.stringify(fold));
        };

        // ---------- 登录态 ----------
        const authStatus = reactive({ logged_in: false, user: null });
        const userName = computed(() => {
            const u = authStatus.user;
            if (!u) return '已登录';
            return u.user_name || u.userkey || '已登录';
        });

        // ---------- 统计 ----------
        const stats = reactive({ total: 0, pending: 0, saved: 0, shared: 0, completed: 0, failed: 0, media_movie: 0, media_tv: 0 });

        // ---------- 扫码登录 ----------
        const qrcodeImage = ref('');
        const qrcodeToken = ref('');
        const qrcodeStatus = ref('');
        const qrcodeMessage = ref('');
        let qrcodeCheckInterval = null;

        const qrcodeStatusText = computed(() => {
            const statusMap = { 'waiting': '等待扫码', 'scanned': '已扫码，请在手机上确认', 'logged_in': '登录成功', 'expired': '二维码已过期', 'canceled': '已取消', 'failed': '登录失败' };
            return qrcodeMessage.value || statusMap[qrcodeStatus.value] || '';
        });
        const qrcodeStatusType = computed(() => {
            const typeMap = { 'waiting': 'info', 'scanned': 'warning', 'logged_in': 'success', 'expired': 'danger', 'canceled': 'danger', 'failed': 'danger' };
            return typeMap[qrcodeStatus.value] || 'info';
        });
        const cookieInput = ref('');

        // ---------- 处理链接 ----------
        const extractedLinks = ref([]);
        const pasteText = ref('');
        const selectedTargetCid = ref(null);
        const directoryTree = ref([]);
        const autoOrganize = ref(true);          // 转存后是否刮削整理到 B
        const selectedLibraryCid = ref(null);    // 整理目标目录 B
        const shareAsFolder = ref(true);         // 按作品整目录分享（剔除违规集）
        const keepSource = ref(true);            // 保留网盘源文件（默认开，删源会导致播放失效）
        const strmUpload115 = ref(false);        // STRM 同步上传到 115
        const selectedStrmUploadCid = ref(null); // 115 上的 STRM 根目录
        const recentLinks = ref([]);

        // ---------- 链接列表 ----------
        const links = ref([]);
        const totalLinks = ref(0);
        const currentPage = ref(1);
        const pageSize = ref(20);
        const filterStatus = ref('');
        const linkSelection = ref([]);
        const mobileChecked = ref([]);

        // ---------- STRM ----------
        const strmFiles = ref([]);
        const strmMode = ref('redirect');
        const strmModeEdit = ref('redirect');
        const externalBaseUrl = ref('');
        const strmUploadCidText = ref('');  // STRM 卡展示：已配置的 115 STRM 根 cid

        // ---------- 媒体库 ----------
        const mediaItems = ref([]);
        const mediaCategory = ref('');
        const mediaKeyword = ref('');
        const mediaCounts = reactive({ movie: 0, tv: 0 });
        const mediaTotal = ref(0);
        const mediaDialogVisible = ref(false);
        const selectedMedia = ref(null);

        // ---------- WebDAV ----------
        const davServer = reactive({ user: '', password: '', url_hint: '', enabled: true, strm_dir: '' });
        const davConns = ref([]);
        const davForm = reactive({ name: '', url: '', username: '', password: '' });
        const davBrowseVisible = ref(false);
        const browseConn = ref(null);
        const browsePath = ref('/');
        const browseItems = ref([]);
        const browseLoading = ref(false);

        // ---------- AI ----------
        const aiCfg = reactive({ api_url: '', api_key: '', api_key_masked: '', model: '' });
        const aiModels = ref([]);
        const aiCandidates = ref([]);
        const aiSelection = ref([]);
        const aiResults = ref([]);
        const aiStatusFilter = ref('completed');

        // ---------- TMDB ----------
        const tmdbCfg = reactive({ api_key: '', api_key_masked: '', proxy: '', language: 'zh-CN', enabled: false, api_key_set: false });

        // ---------- 对话框 / 任务 ----------
        const taskDialogVisible = ref(false);
        const currentTask = ref(null);
        const taskProgress = ref(0);
        const taskStatus = ref('');
        const detailDialogVisible = ref(false);
        const selectedLink = ref(null);
        let taskCheckInterval = null;

        // ---------- 模块 B：媒体库整理分享 ----------
        const libSources = ref('');
        const libLibraryCid = ref('');
        const libDryRun = ref(true);
        const libResult = ref(null);

        // ---------- 模块 C：违规分享清理 ----------
        const cleanupDryRun = ref(true);
        const cleanupExpiredToo = ref(false);
        const cleanupResult = ref(null);
        const myShares = ref([]);

        const stateText = (st) => ({1:'正常',6:'违规',7:'已过期'}[st] || ('状态'+st));
        const stateTagType = (st) => ({1:'success',6:'danger',7:'info'}[st] || '');
        const fmtTime = (ts) => ts ? new Date(ts*1000).toLocaleString('zh-CN') : '';

        const pollTaskResult = (taskId, onDone) => {
            const iv = setInterval(async () => {
                try {
                    const r = await (await fetch(`/api/tasks/${taskId}`)).json();
                    if (r.success) {
                        currentTask.value = r.data;
                        if (r.data.total > 0) taskProgress.value = Math.round((r.data.progress / r.data.total) * 100);
                        if (r.data.status === 'completed' || r.data.status === 'failed') {
                            clearInterval(iv);
                            loading.value = false;
                            try { onDone(JSON.parse(r.data.result || '{}'), r.data); } catch { onDone({}, r.data); }
                            if (r.data.status === 'failed') ElMessage.error('任务失败: ' + (r.data.message || ''));
                        }
                    }
                } catch (e) { clearInterval(iv); loading.value = false; ElMessage.error('查询任务失败: ' + e.message); }
            }, 1500);
        };

        const runLibrary = async () => {
            const sources = (libSources.value || '').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
            if (!sources.length) { ElMessage.warning('请至少填一个源目录'); return; }
            if (!libLibraryCid.value.trim()) { ElMessage.warning('请填视频根目录 cid'); return; }
            loading.value = true; libResult.value = null;
            try {
                const r = await (await fetch('/api/library/organize', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ sources, library_cid: libLibraryCid.value.trim(), dry_run: libDryRun.value })
                })).json();
                if (r.success) {
                    ElMessage.success(r.data.message);
                    taskDialogVisible.value = true; currentTask.value = { id: r.data.task_id };
                    pollTaskResult(r.data.task_id, (res) => { libResult.value = res; loadStats(); });
                } else { loading.value = false; ElMessage.error(r.detail || r.message || '启动失败'); }
            } catch (e) { loading.value = false; ElMessage.error('启动失败: ' + e.message); }
        };

        const runCleanup = async () => {
            loading.value = true; cleanupResult.value = null;
            const extra = cleanupExpiredToo.value ? [7] : null;
            try {
                const r = await (await fetch('/api/cleanup/violations', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ dry_run: cleanupDryRun.value, extra_states: extra })
                })).json();
                if (r.success) {
                    ElMessage.success(r.data.message);
                    taskDialogVisible.value = true; currentTask.value = { id: r.data.task_id };
                    pollTaskResult(r.data.task_id, (res) => { cleanupResult.value = res; loadMyShares(); loadStats(); });
                } else { loading.value = false; ElMessage.error(r.detail || r.message || '启动失败'); }
            } catch (e) { loading.value = false; ElMessage.error('启动失败: ' + e.message); }
        };

        const loadMyShares = async () => {
            try {
                const r = await (await fetch('/api/shares/my?offset=0&limit=100')).json();
                if (r.success) myShares.value = (r.data && r.data.list) || [];
            } catch (e) { console.error('加载我的分享失败', e); }
        };

        // ================= 方法 =================
        const checkAuthStatus = async () => {
            try {
                const response = await fetch('/api/auth/status');
                const result = await response.json();
                if (result.success) {
                    authStatus.logged_in = result.data.logged_in;
                    authStatus.user = result.data.user;
                }
            } catch (error) { console.error('检查登录状态失败:', error); }
        };

        const loadStats = async () => {
            try {
                const response = await fetch('/api/stats');
                const result = await response.json();
                if (result.success) Object.assign(stats, result.data);
            } catch (error) { console.error('加载统计数据失败:', error); }
        };

        const loadRecent = async () => {
            try {
                const r = await (await fetch('/api/links?limit=8&offset=0')).json();
                if (r.success) recentLinks.value = r.data.links;
            } catch (e) { /* ignore */ }
        };

        const getQrcode = async () => {
            try {
                loading.value = true;
                const response = await fetch('/api/auth/qrcode');
                const result = await response.json();
                if (result.success) {
                    qrcodeImage.value = result.data.qrcode;
                    qrcodeToken.value = result.data.token;
                    qrcodeStatus.value = 'waiting';
                    qrcodeMessage.value = '';
                    startQrcodeCheck();
                } else ElMessage.error('获取二维码失败');
            } catch (error) { ElMessage.error('获取二维码失败: ' + error.message); }
            finally { loading.value = false; }
        };

        const startQrcodeCheck = () => {
            if (qrcodeCheckInterval) clearInterval(qrcodeCheckInterval);
            qrcodeCheckInterval = setInterval(async () => {
                try {
                    const response = await fetch('/api/auth/qrcode/status');
                    const result = await response.json();
                    if (result.success) {
                        qrcodeStatus.value = result.data.status;
                        qrcodeMessage.value = result.data.message || '';
                        if (result.data.status === 'logged_in') {
                            clearInterval(qrcodeCheckInterval);
                            ElMessage.success('登录成功');
                            await checkAuthStatus();
                            await loadStats();
                            await loadDirectoryTree();
                        } else if (['expired', 'canceled'].includes(result.data.status)) {
                            clearInterval(qrcodeCheckInterval);
                        } else if (result.data.status === 'failed') {
                            clearInterval(qrcodeCheckInterval);
                            ElMessage.error(result.data.message || '扫码登录失败，请重试');
                        }
                    }
                } catch (error) { console.error('检查二维码状态失败:', error); }
            }, 2000);
        };

        const loginByCookie = async () => {
            if (!cookieInput.value) { ElMessage.warning('请输入Cookie'); return; }
            try {
                loading.value = true;
                const response = await fetch('/api/auth/cookie', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ cookies: cookieInput.value })
                });
                const result = await response.json();
                if (result.success) {
                    ElMessage.success('登录成功');
                    await checkAuthStatus(); await loadStats(); await loadDirectoryTree();
                } else ElMessage.error('登录失败: ' + (result.message || '未知错误'));
            } catch (error) { ElMessage.error('登录失败: ' + error.message); }
            finally { loading.value = false; }
        };

        const logout = async () => {
            try {
                await ElMessageBox.confirm('确定要退出登录吗？', '提示', { confirmButtonText: '确定', cancelButtonText: '取消', type: 'warning' });
                authStatus.logged_in = false; authStatus.user = null;
                activeTab.value = 'dashboard';
                ElMessage.success('已退出登录');
            } catch { /* 用户取消 */ }
        };

        const handleFileChange = async (file) => {
            if (!file) return;
            try {
                loading.value = true;
                const formData = new FormData();
                formData.append('file', file.raw);
                const response = await fetch('/api/links/extract', { method: 'POST', body: formData });
                const result = await response.json();
                if (result.success) {
                    const text = result.data.links.map(l => l.original_link).join('\n');
                    pasteText.value = pasteText.value ? pasteText.value + '\n' + text : text;
                    ElMessage.success(`已从文件提取 ${result.data.count} 个链接，已并入文本框`);
                } else ElMessage.error('提取链接失败');
            } catch (error) { ElMessage.error('提取链接失败: ' + error.message); }
            finally { loading.value = false; }
        };

        const processPasteText = async () => {
            if (!pasteText.value.trim()) { ElMessage.warning('请输入分享链接'); return; }
            await processLinksText(pasteText.value);
        };

        const processLinksText = async (text) => {
            try {
                loading.value = true;
                const payload = { text };
                const cidOf = (v) => (Array.isArray(v) ? v[v.length - 1] : v);
                if (selectedTargetCid.value) {
                    payload.target_cid = cidOf(selectedTargetCid.value);
                }
                if (autoOrganize.value && selectedLibraryCid.value) {
                    payload.library_cid = cidOf(selectedLibraryCid.value);
                }
                if (autoOrganize.value) {
                    payload.share_as_folder = !!shareAsFolder.value;
                    // 处理前持久化 keepSource 到 settings（任务线程读 settings 决定是否删源）
                    try {
                        await fetch('/api/strm/mode', {
                            method: 'POST', headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ mode: strmModeEdit.value,
                                                   cleanup_after_share: !keepSource.value })
                        });
                    } catch (e) { /* ignore，不阻塞主流程 */ }
                    if (strmUpload115.value) {
                        if (!selectedStrmUploadCid.value) {
                            ElMessage.warning('已开启 STRM 上传，请选择 115 上的 STRM 根目录');
                            loading.value = false;
                            return;
                        }
                        const upCid = cidOf(selectedStrmUploadCid.value);
                        // 先持久化到 settings（任务线程读 settings 决定是否上传）
                        try {
                            await fetch('/api/strm/mode', {
                                method: 'POST', headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({ mode: strmModeEdit.value,
                                                       strm_upload_enabled: true, strm_upload_cid: upCid })
                            });
                        } catch (e) { /* ignore，不阻塞主流程 */ }
                        payload.strm_upload = true;
                        payload.strm_upload_cid = upCid;
                    } else {
                        payload.strm_upload = false;
                    }
                }
                const response = await fetch('/api/links/process', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const result = await response.json();
                if (result.success) {
                    ElMessage.success(result.data.message);
                    taskDialogVisible.value = true;
                    currentTask.value = { id: result.data.task_id };
                    startTaskCheck(result.data.task_id);
                } else ElMessage.error('处理失败: ' + (result.message || '未知错误'));
            } catch (error) { ElMessage.error('处理失败: ' + error.message); }
            finally { loading.value = false; }
        };

        const startTaskCheck = (taskId) => {
            if (taskCheckInterval) clearInterval(taskCheckInterval);
            taskCheckInterval = setInterval(async () => {
                try {
                    const response = await fetch(`/api/tasks/${taskId}`);
                    const result = await response.json();
                    if (result.success) {
                        currentTask.value = result.data;
                        if (result.data.total > 0) taskProgress.value = Math.round((result.data.progress / result.data.total) * 100);
                        if (result.data.status === 'running') taskStatus.value = '';
                        else if (result.data.status === 'completed') {
                            taskStatus.value = 'success';
                            clearInterval(taskCheckInterval);
                            setTimeout(() => {
                                taskDialogVisible.value = false;
                                loadLinks(); loadStats(); loadRecent(); loadStrmFiles(); loadMedia();
                            }, 1500);
                        } else if (result.data.status === 'failed') {
                            taskStatus.value = 'exception';
                            clearInterval(taskCheckInterval);
                            ElMessage.error('任务失败: ' + result.data.message);
                        }
                    }
                } catch (error) { console.error('检查任务状态失败:', error); }
            }, 1000);
        };

        const loadLinks = async () => {
            try {
                loading.value = true;
                const params = new URLSearchParams({ limit: pageSize.value, offset: (currentPage.value - 1) * pageSize.value });
                if (filterStatus.value) params.append('status', filterStatus.value);
                const response = await fetch(`/api/links?${params}`);
                const result = await response.json();
                if (result.success) { links.value = result.data.links; totalLinks.value = result.data.total; }
            } catch (error) { ElMessage.error('加载链接列表失败: ' + error.message); }
            finally { loading.value = false; }
        };

        const viewLinkDetail = (link) => { selectedLink.value = link; detailDialogVisible.value = true; };

        const deleteLink = async (linkId) => {
            try {
                await ElMessageBox.confirm('确定要删除这个链接吗？（会连带删除 STRM 文件）', '提示', { confirmButtonText: '确定', cancelButtonText: '取消', type: 'warning' });
                const response = await fetch(`/api/links/${linkId}`, { method: 'DELETE' });
                const result = await response.json();
                if (result.success) { ElMessage.success('删除成功'); await loadLinks(); await loadStats(); loadStrmFiles(); }
                else ElMessage.error('删除失败');
            } catch { /* 用户取消 */ }
        };

        // ---------- 批量删除 ----------
        const isLinkChecked = (link) => mobileChecked.value.some(x => x.id === link.id);
        const toggleMobileSelect = (link) => {
            const i = mobileChecked.value.findIndex(x => x.id === link.id);
            if (i >= 0) mobileChecked.value.splice(i, 1);
            else mobileChecked.value.push(link);
        };
        // 移动端全选 / 半选状态
        const allMobileChecked = computed(() => links.value.length > 0 && links.value.every(l => mobileChecked.value.some(x => x.id === l.id)));
        const someMobileChecked = computed(() => mobileChecked.value.length > 0 && !allMobileChecked.value);
        const toggleMobileSelectAll = () => {
            if (allMobileChecked.value) mobileChecked.value = [];
            else mobileChecked.value = [...links.value];
        };
        const batchDeleteLinks = async () => {
            // 桌面：表格 selection；移动端：checkbox 选择
            const sel = (isMobile.value ? mobileChecked.value : linkSelection.value);
            if (!sel.length) { ElMessage.warning('请先勾选要删除的记录'); return; }
            try {
                await ElMessageBox.confirm(`确定批量删除选中的 ${sel.length} 条记录吗？（连带删除对应 STRM 文件）`, '批量删除', { confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning', confirmButtonClass: 'el-button--danger' });
                loading.value = true;
                const r = await (await fetch('/api/links/batch-delete', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ ids: sel.map(x => x.id) })
                })).json();
                if (r.success) {
                    ElMessage.success(`批量删除完成：成功 ${r.data.ok}，失败 ${r.data.fail}`);
                    mobileChecked.value = [];
                    await loadLinks(); await loadStats(); loadStrmFiles(); loadMedia();
                } else ElMessage.error('批量删除失败');
            } catch (e) { if (e !== 'cancel') ElMessage.error('批量删除失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const exportLinks = async (format) => {
            try { window.open(`/api/links/export?format=${format}`, '_blank'); }
            catch (error) { ElMessage.error('导出失败: ' + error.message); }
        };

        // ---------- STRM ----------
        const loadStrmFiles = async () => {
            try {
                const response = await fetch('/api/strm/list');
                const result = await response.json();
                if (result.success) strmFiles.value = result.data;
            } catch (error) { console.error('加载STRM文件列表失败:', error); }
        };

        const loadStrmMode = async () => {
            try {
                const r = await (await fetch('/api/strm/mode')).json();
                if (r.success) {
                    strmMode.value = r.data.mode;
                    strmModeEdit.value = r.data.mode;
                    externalBaseUrl.value = r.data.external_base_url || '';
                    strmUpload115.value = !!r.data.strm_upload_enabled;
                    strmUploadCidText.value = r.data.strm_upload_cid || '';
                    keepSource.value = r.data.cleanup_after_share !== undefined
                        ? !r.data.cleanup_after_share : true;
                }
            } catch (e) { /* ignore */ }
        };

        const saveStrmMode = async () => {
            try {
                loading.value = true;
                const body = { mode: strmModeEdit.value, external_base_url: externalBaseUrl.value,
                               strm_upload_enabled: strmUpload115.value };
                const r = await (await fetch('/api/strm/mode', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                })).json();
                if (r.success) { ElMessage.success('已保存'); strmMode.value = strmModeEdit.value; loadStrmMode(); }
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const batchRegenerate = async () => {
            try {
                loading.value = true;
                const r = await (await fetch('/api/strm/batch-regenerate', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
                })).json();
                if (r.success) {
                    ElMessage.success(`重生成完成：成功 ${r.data.ok}，失败 ${r.data.fail}`);
                    loadStrmFiles();
                }
            } catch (e) { ElMessage.error('重生成失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const viewStrmContent = async (filename) => {
            try {
                const response = await fetch(`/api/strm/${encodeURIComponent(filename)}`);
                const result = await response.json();
                if (result.success) {
                    ElMessageBox.alert(`<pre style="max-height: 400px; overflow: auto; word-break: break-all;">${result.data.content}</pre>`, `STRM文件: ${filename}`,
                        { dangerouslyUseHTMLString: true, confirmButtonText: '关闭' });
                }
            } catch (error) { ElMessage.error('查看失败: ' + error.message); }
        };

        const downloadStrm = (path) => {
            const filename = path.split('/').pop();
            window.open(`/api/strm/${encodeURIComponent(filename)}?raw=1`, '_blank');
        };

        const playLink = (link) => {
            const name = (link.file_name || 'video').replace(/[\\/:*?"<>|]/g, ' ');
            openPlayer(name, `/play/${link.id}/${encodeURIComponent(name)}`);
        };

        const playLinkByName = (strmName) => {
            // 从 STRM 文件内容取 /play/{id} 地址
            fetch(`/api/strm/${encodeURIComponent(strmName)}`)
                .then(r => r.json())
                .then(j => {
                    const content = j.data && j.data.content || '';
                    const m = content.match(/\/play\/(\d+)/);
                    if (m) openPlayer(strmName.replace(/\.strm$/i, ''), `/play/${m[1]}/${encodeURIComponent(strmName.replace(/\.strm$/i, ''))}`);
                    else if (content.startsWith('http')) openPlayer(strmName, content);
                    else ElMessage.warning('该 STRM 无可播放地址');
                });
        };

        // ---------- 媒体库 ----------
        const loadMedia = async () => {
            try {
                loading.value = true;
                const params = new URLSearchParams();
                if (mediaCategory.value) params.append('category', mediaCategory.value);
                if (mediaKeyword.value) params.append('keyword', mediaKeyword.value);
                const r = await (await fetch(`/api/media/list?${params}`)).json();
                if (r.success) {
                    mediaItems.value = r.data.items;
                    mediaCounts.movie = r.data.movie;
                    mediaCounts.tv = r.data.tv;
                    mediaTotal.value = r.data.total;
                }
            } catch (e) { console.error(e); }
            finally { loading.value = false; }
        };

        const scanMedia = async () => {
            try {
                loading.value = true;
                const r = await (await fetch('/api/media/scan', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })).json();
                if (r.success) {
                    ElMessage.success(`扫描完成，处理 ${r.data.processed} 条记录`);
                    await loadMedia(); loadStats();
                }
            } catch (e) { ElMessage.error('扫描失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const showMediaDetail = (m) => { selectedMedia.value = m; mediaDialogVisible.value = true; };

        const playMedia = (m) => {
            if (!m.source_link_id) { ElMessage.warning('该条目没有关联的播放源'); return; }
            const name = (m.strm_name || m.name || 'video.mp4');
            openPlayer(name, `/play/${m.source_link_id}/${encodeURIComponent(name)}`);
        };

        const removeMedia = async (m) => {
            try {
                await ElMessageBox.confirm(`把「${m.name}」移出媒体库？`, '提示', { type: 'warning' });
                await fetch(`/api/media/${m.id}`, { method: 'DELETE' });
                ElMessage.success('已移出');
                mediaDialogVisible.value = false;
                loadMedia();
            } catch { /* cancel */ }
        };

        const aiRenameOne = async (m) => {
            try {
                loading.value = true;
                const r = await (await fetch(`/api/media/${m.id}/identify`, { method: 'POST' })).json();
                if (r.success) {
                    ElMessage.success(`已识别：${r.data.new}（${r.data.category === 'tv' ? '剧集' : '电影'}）`);
                    mediaDialogVisible.value = false;
                    loadMedia();
                } else ElMessage.error('识别失败');
            } catch (e) { ElMessage.error('识别失败: ' + e.message); }
            finally { loading.value = false; }
        };

        // ---------- TMDB ----------
        const loadTmdbCfg = async () => {
            try {
                const r = await (await fetch('/api/tmdb/config')).json();
                if (r.success) {
                    tmdbCfg.api_key_masked = r.data.api_key_masked;
                    tmdbCfg.proxy = r.data.proxy;
                    tmdbCfg.language = r.data.language;
                    tmdbCfg.enabled = !!r.data.enabled;
                    tmdbCfg.api_key_set = !!r.data.api_key_set;
                }
            } catch (e) { /* ignore */ }
        };

        const saveTmdbCfg = async () => {
            try {
                loading.value = true;
                const r = await (await fetch('/api/tmdb/config', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ api_key: tmdbCfg.api_key || undefined, proxy: tmdbCfg.proxy, enabled: tmdbCfg.enabled })
                })).json();
                if (r.success) { ElMessage.success('TMDB 配置已保存'); tmdbCfg.api_key = ''; loadTmdbCfg(); }
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const testTmdb = async () => {
            try {
                loading.value = true;
                if (tmdbCfg.api_key || tmdbCfg.proxy) await saveTmdbCfg();
                const r = await (await fetch('/api/tmdb/test', { method: 'POST' })).json();
                r.success ? ElMessage.success(r.data.message) : ElMessage.error(r.data.message);
            } catch (e) { ElMessage.error('测试失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const scrapeMediaOne = async (m) => {
            try {
                loading.value = true;
                const r = await (await fetch(`/api/media/${m.id}/scrape`, { method: 'POST' })).json();
                if (r.success) {
                    ElMessage.success(`TMDB 命中：${r.data.name}${r.data.year ? ' (' + r.data.year + ')' : ''}`);
                    mediaDialogVisible.value = false;
                    loadMedia();
                } else ElMessage.warning(r.data.message || 'TMDB 未命中');
            } catch (e) { ElMessage.error('刮削失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const scrapeAllMedia = async () => {
            try {
                await ElMessageBox.confirm('对媒体库里没有海报的条目批量执行 TMDB 刮削？（需要已配置 Key）', 'TMDB 批量刮削', { type: 'info' });
                loading.value = true;
                const r = await (await fetch('/api/media/scrape-all', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ limit: 50 })
                })).json();
                if (r.success) {
                    if (!r.data.total) ElMessage.info('没有需要刮削的条目（都有海报了）');
                    else ElMessage.success(`刮削完成：成功 ${r.data.ok}，未命中 ${r.data.fail}`);
                    loadMedia(); loadStats();
                }
            } catch (e) { if (e !== 'cancel') ElMessage.error('批量刮削失败: ' + e.message); }
            finally { loading.value = false; }
        };

        // ---------- WebDAV ----------
        const loadDavServer = async () => {
            try {
                const r = await (await fetch('/api/dav/server-config')).json();
                if (r.success) {
                    davServer.user = r.data.user;
                    davServer.url_hint = r.data.url_hint;
                    davServer.enabled = !!r.data.enabled;
                    davServer.strm_dir = r.data.strm_dir || '';
                }
            } catch (e) { /* ignore */ }
        };

        const saveDavEnabled = async () => {
            try {
                const r = await (await fetch('/api/dav/server-config', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled: davServer.enabled })
                })).json();
                if (r.success) ElMessage.success(davServer.enabled ? 'WebDAV 服务已开启' : 'WebDAV 服务已关闭');
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
        };

        const saveDavServer = async () => {
            try {
                loading.value = true;
                const r = await (await fetch('/api/dav/server-config', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ user: davServer.user, password: davServer.password })
                })).json();
                if (r.success) { ElMessage.success('已保存'); davServer.password = ''; }
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const loadDavConns = async () => {
            try {
                const r = await (await fetch('/api/dav/connections')).json();
                if (r.success) davConns.value = r.data;
            } catch (e) { /* ignore */ }
        };

        const addDavConn = async () => {
            if (!davForm.name || !davForm.url) { ElMessage.warning('请填写名称和地址'); return; }
            try {
                loading.value = true;
                const r = await (await fetch('/api/dav/connections', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(davForm)
                })).json();
                if (r.success) {
                    ElMessage.success('已添加');
                    Object.assign(davForm, { name: '', url: '', username: '', password: '' });
                    loadDavConns();
                }
            } catch (e) { ElMessage.error('添加失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const removeDavConn = async (c) => {
            try {
                await ElMessageBox.confirm(`删除连接「${c.name}」？`, '提示', { type: 'warning' });
                await fetch(`/api/dav/connections/${c.id}`, { method: 'DELETE' });
                ElMessage.success('已删除');
                loadDavConns();
            } catch { /* cancel */ }
        };

        const testDavConn = async (c) => {
            c._testing = true;
            try {
                const r = await (await fetch(`/api/dav/connections/${c.id}/test`, { method: 'POST' })).json();
                r.success ? ElMessage.success(r.data.message) : ElMessage.error(r.data.message);
            } catch (e) { ElMessage.error('测连失败: ' + e.message); }
            finally { c._testing = false; }
        };

        const browseDavConn = async (c) => {
            browseConn.value = c;
            browsePath.value = '/';
            davBrowseVisible.value = true;
            await browseDavPath('/');
        };

        const browseDavPath = async (path) => {
            if (!browseConn.value) return;
            try {
                browseLoading.value = true;
                const r = await (await fetch(`/api/dav/connections/${browseConn.value.id}/browse`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ path })
                })).json();
                if (r.success) { browsePath.value = r.data.path; browseItems.value = r.data.items; }
                else ElMessage.error('浏览失败');
            } catch (e) { ElMessage.error('浏览失败: ' + e.message); }
            finally { browseLoading.value = false; }
        };

        const parentPath = (p) => {
            const np = p.replace(/\/+$/, '');
            const idx = np.lastIndexOf('/');
            return idx <= 0 ? '/' : np.slice(0, idx);
        };

        const joinDavPath = (base, name) => (base === '/' ? '' : base) + '/' + name;

        const downloadDavFile = (name) => {
            const full = joinDavPath(browsePath.value, name);
            window.open(`/api/dav/connections/${browseConn.value.id}/download?path=${encodeURIComponent(full)}`, '_blank');
        };

        // ---------- AI ----------
        const loadAiCfg = async () => {
            try {
                const r = await (await fetch('/api/ai/config')).json();
                if (r.success) {
                    aiCfg.api_url = r.data.api_url;
                    aiCfg.model = r.data.model;
                    aiCfg.api_key_masked = r.data.api_key_masked;
                }
            } catch (e) { /* ignore */ }
        };

        const saveAiCfg = async () => {
            try {
                loading.value = true;
                const r = await (await fetch('/api/ai/config', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ api_url: aiCfg.api_url, api_key: aiCfg.api_key || undefined, model: aiCfg.model })
                })).json();
                if (r.success) { ElMessage.success('AI 配置已保存'); aiCfg.api_key = ''; loadAiCfg(); }
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const loadAiModels = async () => {
            if (!aiCfg.api_url && !aiCfg.api_key) { ElMessage.warning('请先填写并保存 API URL / Key'); return; }
            try {
                loading.value = true;
                if (aiCfg.api_key) await saveAiCfg();
                const r = await (await fetch('/api/ai/models')).json();
                if (r.success) { aiModels.value = r.data; ElMessage.success(`拉取到 ${r.data.length} 个模型`); }
                else ElMessage.error(r.detail || '拉取失败');
            } catch (e) { ElMessage.error('拉取模型失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const testAi = async () => {
            try {
                loading.value = true;
                if (aiCfg.api_key || aiCfg.api_url || aiCfg.model) await saveAiCfg();
                const r = await (await fetch('/api/ai/test', { method: 'POST' })).json();
                r.success ? ElMessage.success(r.data.message) : ElMessage.error(r.data.message);
            } catch (e) { ElMessage.error('测试失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const loadAiCandidates = async () => {
            try {
                loading.value = true;
                const params = new URLSearchParams({ limit: 200 });
                if (aiStatusFilter.value) params.append('status', aiStatusFilter.value);
                const r = await (await fetch(`/api/links?${params}`)).json();
                if (r.success) aiCandidates.value = r.data.links;
            } catch (e) { ElMessage.error('加载失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const runAiRename = async () => {
            try {
                await ElMessageBox.confirm(
                    `对选中的 ${aiSelection.value.length} 条记录执行 AI 识别改名？会重命名 STRM 文件并同步媒体库。`,
                    '确认', { type: 'warning' });
                loading.value = true;
                const r = await (await fetch('/api/ai/rename-links', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ link_ids: aiSelection.value.map(x => x.id), apply_library: true })
                })).json();
                if (r.success) {
                    aiResults.value = r.data;
                    const ok = r.data.filter(x => x.success).length;
                    ElMessage.success(`完成：成功 ${ok} / ${r.data.length}`);
                    loadLinks(); loadMedia(); loadStrmFiles();
                }
            } catch (e) {
                if (e !== 'cancel') ElMessage.error('改名失败: ' + e.message);
            } finally { loading.value = false; }
        };

        const openAiTab = () => {
            activeTab.value = 'ai';
            fold.aiRun = true;
            loadAiCandidates();
        };

        // ---------- 工具 ----------
        const getStatusType = (status) => {
            const typeMap = { 'pending': 'warning', 'saved': 'info', 'shared': 'primary', 'completed': 'success', 'canceled': 'info', 'skipped': 'info', 'failed': 'danger' };
            return typeMap[status] || 'info';
        };
        const getStatusText = (status) => {
            const textMap = { 'pending': '待处理', 'saved': '已转存', 'shared': '已分享', 'completed': '已完成', 'canceled': '已取消', 'skipped': '跳过', 'failed': '失败' };
            return textMap[status] || status;
        };
        const shortLink = (code) => code ? `115.com/s/${code}` : '-';
        const getAuditType = (status) => {
            const typeMap = { 'unknown': 'info', 'pending': 'warning', 'passed': 'success', 'failed': 'danger' };
            return typeMap[status] || 'info';
        };
        const getAuditText = (status) => {
            const textMap = { 'unknown': '未知', 'pending': '审核中', 'passed': '已通过', 'failed': '未通过' };
            return textMap[status] || status;
        };
        const formatFileSize = (bytes) => {
            if (!bytes) return '-';
            const units = ['B', 'KB', 'MB', 'GB', 'TB'];
            let size = bytes, unitIndex = 0;
            while (size >= 1024 && unitIndex < units.length - 1) { size /= 1024; unitIndex++; }
            return `${size.toFixed(2)} ${units[unitIndex]}`;
        };
        const copyShareLink = async (link) => {
            let text = link.my_share_link || '';
            if (link.my_receive_code) {
                if (!text.includes('password=')) text += `?password=${link.my_receive_code}`;
                text += ` 提取码：${link.my_receive_code}`;
            }
            copyText(text, '已复制分享链接和提取码');
        };
        const copyText = async (text, msg = '已复制') => {
            try {
                await navigator.clipboard.writeText(text);
                ElMessage.success(msg);
            } catch {
                const textarea = document.createElement('textarea');
                textarea.value = text;
                document.body.appendChild(textarea);
                textarea.select();
                document.execCommand('copy');
                document.body.removeChild(textarea);
                ElMessage.success(msg);
            }
        };
        const loadDirectoryTree = async () => {
            try {
                const response = await fetch('/api/directories');
                const result = await response.json();
                if (result.success) directoryTree.value = result.data;
            } catch (error) { console.error('加载目录树失败:', error); }
        };

        // ---------- 生命周期 ----------
        onMounted(async () => {
            await checkAuthStatus();
            await loadStats();
            await loadLinks();
            await loadRecent();
            await loadStrmFiles();
            await loadStrmMode();
            await loadMedia();
            await loadDavServer();
            await loadDavConns();
            await loadAiCfg();
            await loadTmdbCfg();
            if (authStatus.logged_in) await loadDirectoryTree();
            if (authStatus.logged_in) loadMyShares();
            setInterval(loadStats, 10000);
        });

        return {
            activeTab, loading, isMobile, fold, toggleFold, themeDark, toggleTheme,
            authStatus, userName, stats,
            qrcodeImage, qrcodeToken, qrcodeStatus, qrcodeMessage, qrcodeStatusText, qrcodeStatusType,
            cookieInput,
            extractedLinks, pasteText, selectedTargetCid, directoryTree, autoOrganize, selectedLibraryCid, recentLinks,
            shareAsFolder, keepSource, strmUpload115, selectedStrmUploadCid,
            links, totalLinks, currentPage, pageSize, filterStatus, linkSelection, mobileChecked,
            strmFiles, strmMode, strmModeEdit, externalBaseUrl, strmUploadCidText,
            mediaItems, mediaCategory, mediaKeyword, mediaCounts, mediaTotal,
            mediaDialogVisible, selectedMedia,
            davServer, davConns, davForm, davBrowseVisible, browseConn, browsePath, browseItems, browseLoading,
            aiCfg, aiModels, aiCandidates, aiSelection, aiResults, aiStatusFilter,
            tmdbCfg,
            taskDialogVisible, currentTask, taskProgress, taskStatus,
            detailDialogVisible, selectedLink,
            checkAuthStatus, getQrcode, loginByCookie, logout, handleFileChange,
            processPasteText, loadLinks, viewLinkDetail, deleteLink, exportLinks,
            isLinkChecked, toggleMobileSelect, toggleMobileSelectAll, allMobileChecked, someMobileChecked, batchDeleteLinks,
            loadStrmFiles, saveStrmMode, batchRegenerate, viewStrmContent, downloadStrm,
            playLink, playLinkByName, openPlayer, closePlayer,
            playerVisible, playerUrl, playerTitle,
            loadMedia, scanMedia, showMediaDetail, playMedia, removeMedia, aiRenameOne,
            scrapeMediaOne, scrapeAllMedia, loadTmdbCfg, saveTmdbCfg, testTmdb,
            saveDavServer, saveDavEnabled, addDavConn, removeDavConn, testDavConn, browseDavConn, browseDavPath, parentPath, joinDavPath, downloadDavFile,
            saveAiCfg, loadAiModels, testAi, loadAiCandidates, runAiRename, openAiTab,
            getStatusType, getStatusText, getAuditType, getAuditText,
            formatFileSize, shortLink, copyShareLink, copyText,
            // 模块 B / C
            libSources, libLibraryCid, libDryRun, libResult, runLibrary,
            cleanupDryRun, cleanupExpiredToo, cleanupResult, myShares, runCleanup, loadMyShares,
            stateText, stateTagType, fmtTime,
        };
    }
});

app.use(ElementPlus);
for (const [key, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(key, component);
    // in-DOM 模板：HTML 把标签名全转小写，多词 PascalCase（如 CircleCheck→circlecheck）
    // 匹配不上注册名，导致图标不渲染。补小写别名兜底。
    const lower = key.toLowerCase();
    if (lower !== key) app.component(lower, component);
}
// Link / Picture 撞原生 HTML 标签（<link>/<picture> 是 void/原生元素），
// Vue 会当原生元素跳过，改用不撞名的别名组件。
app.component('icon-link', ElementPlusIconsVue.Link);
app.component('icon-picture', ElementPlusIconsVue.Picture);
app.mount('#app');
// 挂载完成（DOM 已渲染）再淡出启动层，避免内容先闪一下
if (typeof window.__hideBoot === 'function') {
    requestAnimationFrame(function () { setTimeout(window.__hideBoot, 50); });
}
