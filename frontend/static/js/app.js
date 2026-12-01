// app.js 一旦执行说明脚本没被拦截；挂载完成后再淡出启动层，避免内容闪一下
(function () {
    window.__hideBoot = function () {
        var b = document.getElementById('boot');
        if (!b) return;
        b.classList.add('boot-hide');
        setTimeout(function () { if (b.parentNode) b.parentNode.removeChild(b); }, 400);
    };
})();
const { createApp, ref, reactive, onMounted, computed, watch, nextTick } = Vue;
const { ElMessage, ElMessageBox } = ElementPlus;

const FOLD_KEY = '115hub_fold';
const foldDef = { quick: true, recent: false, strmMode: false, strmList: false, davSrv: true, davConn: false, aiCfg: false, tmdbCfg: false, aiRun: false, login: false, linkList: true, libOrg: false, cleanup: false, transCfg: false, pansouCfg: false };

const app = createApp({
    setup() {
        // ---------- 基础 ----------
        const activeTab = ref('media');
        const goTab = (name) => {
            activeTab.value = name;
            window.scrollTo({ top: 0, behavior: 'smooth' });
        };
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

        // 右侧配置侧边栏：桌面端常驻可收起，移动端退化为 drawer
        const SB_KEY = '115hub_sidebar_collapsed';
        const sidebarCollapsed = ref(localStorage.getItem(SB_KEY) === '1');
        const drawerVisible = ref(false);
        const syncSidebarClass = () => {
            document.body.classList.toggle('sidebar-collapsed', sidebarCollapsed.value);
        };
        const toggleSidebar = () => {
            sidebarCollapsed.value = !sidebarCollapsed.value;
            localStorage.setItem(SB_KEY, sidebarCollapsed.value ? '1' : '0');
            syncSidebarClass();
        };
        const openDrawer = () => { drawerVisible.value = true; };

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
        const stats = reactive({ total: 0, pending: 0, saved: 0, shared: 0, completed: 0, failed: 0, media_movie: 0, media_tv: 0, media_total: 0, media_counts: {} });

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
        // 六分类：电影 / 电视剧 / 综艺 / 动漫 / 动画片（儿童）/ 纪录片
        const CAT_LABELS = { movie: '电影', tv: '电视剧', variety: '综艺', anime: '动漫', cartoon: '动画片', doc: '纪录片' };
        const CAT_ORDER = ['movie', 'tv', 'variety', 'anime', 'cartoon', 'doc'];
        // 分集型分类（有集号按集聚合/命名）：电视剧/综艺/动漫/动画片/纪录片
        const EPISODE_CATS = ['tv', 'variety', 'anime', 'cartoon', 'doc'];
        const isEpisodeCat = (c) => EPISODE_CATS.includes((c || '').toLowerCase());
        const catLabel = (c) => CAT_LABELS[(c || '').toLowerCase()] || '电影';
        const mediaCounts = reactive({ movie: 0, tv: 0, variety: 0, anime: 0, cartoon: 0, doc: 0, all: 0 });
        const mediaTotal = ref(0);
        const statsCollapsed = ref(window.innerWidth < 768);  // 移动端统计卡默认收起，给海报墙让位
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
        const libDryRun = ref(false);
        const libDeleteAfter = ref(false);
        const libDirTemplate = ref('{title} ({year}) {tmdb-id}');
        const libEpisodeTemplate = ref('{title} S{sxx}E{exx}【{quality}】');
        const libMovieTemplate = ref('{title} ({year})【{quality}】');
        const libResult = ref(null);
        const libCfgDirty = ref(false);

        const loadLibraryCfg = async () => {
            try {
                const r = await (await fetch('/api/library/config')).json();
                if (r.success) {
                    const d = r.data || {};
                    libSources.value = d.sources || '';
                    libLibraryCid.value = d.library_cid || '';
                    libDryRun.value = d.dry_run !== undefined ? !!d.dry_run : false;
                    libDeleteAfter.value = !!d.delete_after;
                    libDirTemplate.value = d.dir_template || '{title} ({year}) {tmdb-id}';
                    libEpisodeTemplate.value = d.episode_template || '{title} S{sxx}E{exx}【{quality}】';
                    libMovieTemplate.value = d.movie_template || '{title} ({year})【{quality}】';
                }
            } catch (e) { /* ignore */ }
        };
        // 静默落库（执行前自动保存用，不弹 toast）
        const saveLibraryCfgSilent = async () => {
            const r = await (await fetch('/api/library/config', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    sources: libSources.value || '',
                    library_cid: libLibraryCid.value.trim(),
                    dry_run: libDryRun.value,
                    delete_after: libDeleteAfter.value,
                    dir_template: libDirTemplate.value || '',
                    episode_template: libEpisodeTemplate.value || '',
                    movie_template: libMovieTemplate.value || '',
                })
            })).json();
            if (r.success) { libCfgDirty.value = false; return true; }
            return false;
        };
        const saveLibraryCfg = async () => {
            try {
                loading.value = true;
                const ok = await saveLibraryCfgSilent();
                if (ok) ElMessage.success('整理分享配置已保存');
                else ElMessage.error('保存失败');
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
            finally { loading.value = false; }
        };

        // ---------- 模块 C：违规分享清理 ----------
        const cleanupDryRun = ref(true);
        const cleanupExpiredToo = ref(false);
        const cleanupResult = ref(null);
        const myShares = ref([]);

        // share_state 后端有两种来源：webapi 返回数字、proapi 返回字符串，统一按字符串比
        const stateText = (st) => ({'1':'正常','6':'违规','7':'已过期'}[String(st)] || ('状态'+st));
        const stateTagType = (st) => ({'1':'success','6':'danger','7':'info'}[String(st)] || '');

        // 违规判定：share_state=6（分享被封禁）或 have_vio_file=1（内含违规文件，APP 标红「违规」）。
        // 注意 have_vio_file=1 时 share_state 仍是 1，只看 share_state 会显示成绿色「正常」。
        const shareTagType = (row) => {
            if (String(row?.share_state) === '6') return 'danger';
            if (Number(row?.have_vio_file) === 1) return 'danger';
            return {'1':'success','7':'info'}[String(row?.share_state)] || '';
        };
        const shareTagText = (row) => {
            if (String(row?.share_state) === '6') return '违规';
            if (Number(row?.have_vio_file) === 1) return '违规';
            return row?.share_state_text || stateText(row?.share_state);
        };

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
            if (!libDryRun.value) {
                // 正式执行会真的移动/重命名/生成分享/删源，必须二次确认
                const delLine = libDeleteAfter.value
                    ? '4. 分享成功后<strong>删除</strong>该作品文件夹（源文件随之删除，分享链接仍可播放）<br>'
                    : '4. 源文件保留不动（不会删除）<br>';
                try {
                    await ElMessageBox.confirm(
                        '正式执行会在 115 上真实改动文件：<br>' +
                        '1. 在视频根目录建立作品文件夹<br>' +
                        '2. 把源目录里的视频移动并重命名为标准名<br>' +
                        '3. 为每个作品生成永久分享链接<br>' +
                        delLine + '<br>' +
                        '确定要正式执行吗？',
                        '确认正式整理',
                        { confirmButtonText: '确定执行', cancelButtonText: '取消', type: 'warning', dangerouslyUseHTMLString: true }
                    );
                } catch (e) { return; }
            }
            loading.value = true; libResult.value = null;
            try {
                // 执行前自动落库当前配置（免得没点💾导致开关没生效）
                await saveLibraryCfgSilent().catch(() => false);
                const r = await (await fetch('/api/library/organize', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ sources, library_cid: libLibraryCid.value.trim(), dry_run: libDryRun.value, delete_after: libDeleteAfter.value })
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

        // ---------- 违规分享自动监控 ----------
        const vioMonitorEnabled = ref(true);
        const vioMonitorInterval = ref(300);
        const vioMonitorStatus = ref(null);
        const autoCancelShares = ref(false);   // 总闸：是否允许自动取消任何分享

        const loadVioMonitor = async () => {
            try {
                const r = await (await fetch('/api/cleanup/monitor')).json();
                if (r.success && r.data) {
                    vioMonitorEnabled.value = !!r.data.enabled;
                    vioMonitorInterval.value = r.data.interval || 300;
                    vioMonitorStatus.value = r.data;
                    if (typeof r.data.auto_cancel === 'boolean') {
                        autoCancelShares.value = r.data.auto_cancel;
                    }
                }
            } catch (e) { console.error('加载违规监控状态失败', e); }
        };

        const saveAutoCancel = async () => {
            try {
                const r = await (await fetch('/api/cleanup/monitor', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ auto_cancel: autoCancelShares.value })
                })).json();
                if (r.success) {
                    vioMonitorStatus.value = r.data;
                    ElMessage.success(autoCancelShares.value ? '已允许自动取消分享' : '已禁止自动取消分享');
                } else { ElMessage.error(r.detail || r.message || '保存失败'); }
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
        };

        const saveVioMonitor = async () => {
            try {
                const r = await (await fetch('/api/cleanup/monitor', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        enabled: vioMonitorEnabled.value,
                        interval: vioMonitorInterval.value
                    })
                })).json();
                if (r.success) {
                    vioMonitorStatus.value = r.data;
                    ElMessage.success('违规监控设置已保存');
                } else { ElMessage.error(r.detail || r.message || '保存失败'); }
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
        };

        const scanViolationsNow = async () => {
            loading.value = true;
            try {
                const r = await (await fetch('/api/cleanup/monitor', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ scan_now: true })
                })).json();
                if (r.success && r.data) {
                    vioMonitorStatus.value = r.data;
                    const v = r.data.violations || 0;
                    const c = (r.data.canceled || []).length;
                    if (r.data.paused) {
                        ElMessage.warning(r.data.paused_reason || '已暂停自动取消分享');
                    } else if (v) {
                        ElMessage.warning(`发现 ${v} 条违规分享，已自动取消 ${c} 条`);
                    } else { ElMessage.success('没有违规分享'); }
                    loadMyShares();
                } else { ElMessage.error(r.detail || r.message || '扫描失败'); }
            } catch (e) { ElMessage.error('扫描失败: ' + e.message); }
            finally { loading.value = false; }
        };

        // ---------- 盘搜自动监控 ----------
        const pansouCfg = reactive({
            enabled: false, api_base: 'http://localhost:8888',
            auth_user: '', auth_pass: '',
            interval: 600, limit: 10, min_year: 0, max_year: 0,
            version_strategy: 'highest_quality'
        });
        const pansouStatus = ref(null);
        const pansouResults = ref([]);
        const pansouBusy = ref(false);
        const pansouDryRun = ref(true);
        const pansouKeywordsText = ref('');
        const pansouBlacklistText = ref('');
        const pansouWhitelistText = ref('');
        const pansouFormatsText = ref('');

        const pansouStrategyHint = computed(() => {
            const m = {
                highest_quality: '同一集只留画质最高的一版，更优的会替换旧版本（旧文件保留不删）',
                lowest_size: '同一集只留体积最小的一版，更优的会替换旧版本（旧文件保留不删）',
                keep_both: '同一集最多留两版（最优 + 次优），第三版会被替换掉'
            };
            return m[pansouCfg.version_strategy] || '';
        });

        const pansouStatusType = (s) => {
            const m = { '新增': 'success', '替换': 'warning', '跳过': 'info', '预演': 'info', '失败': 'danger' };
            return m[s] || 'info';
        };

        const splitList = (t) => (t || '').split(/[,，\n]/).map(s => s.trim()).filter(Boolean);

        const loadPansouCfg = async () => {
            try {
                const r = await (await fetch('/api/pansou/config')).json();
                if (r.success && r.data) {
                    const d = r.data;
                    pansouCfg.enabled = !!d.enabled;
                    if (d.api_base) pansouCfg.api_base = d.api_base;
                    pansouCfg.auth_user = d.auth_user || '';
                    pansouCfg.auth_pass = d.auth_pass || '';
                    pansouCfg.interval = d.interval || 600;
                    pansouCfg.limit = d.limit || 10;
                    pansouCfg.min_year = d.min_year || 0;
                    pansouCfg.max_year = d.max_year || 0;
                    pansouCfg.version_strategy = d.version_strategy || 'highest_quality';
                    pansouKeywordsText.value = (d.keywords || []).join('\n');
                    pansouBlacklistText.value = (d.name_blacklist || []).join(',');
                    pansouWhitelistText.value = (d.name_whitelist || []).join(',');
                    pansouFormatsText.value = (d.formats || []).join(',');
                    pansouStatus.value = d;
                    if (Array.isArray(d.last_results)) pansouResults.value = d.last_results;
                }
            } catch (e) { console.error('加载盘搜配置失败', e); }
        };

        const savePansouCfg = async () => {
            try {
                const r = await (await fetch('/api/pansou/config', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        enabled: pansouCfg.enabled,
                        api_base: pansouCfg.api_base,
                        auth_user: pansouCfg.auth_user,
                        auth_pass: pansouCfg.auth_pass,
                        interval: pansouCfg.interval,
                        limit: pansouCfg.limit,
                        min_year: pansouCfg.min_year || 0,
                        max_year: pansouCfg.max_year || 0,
                        keywords: splitList(pansouKeywordsText.value),
                        name_blacklist: splitList(pansouBlacklistText.value),
                        name_whitelist: splitList(pansouWhitelistText.value),
                        formats: splitList(pansouFormatsText.value),
                        version_strategy: pansouCfg.version_strategy
                    })
                })).json();
                if (r.success) {
                    pansouStatus.value = r.data;
                    ElMessage.success('盘搜监控配置已保存');
                } else { ElMessage.error(r.detail || r.message || '保存失败'); }
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
        };

        const scanPansouNow = async () => {
            pansouBusy.value = true;
            try {
                const r = await (await fetch('/api/pansou/scan', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ dry_run: pansouDryRun.value })
                })).json();
                if (r.success && r.data) {
                    pansouResults.value = r.data.results || [];
                    const t = r.data.total || 0, a = r.data.added || 0;
                    if (pansouDryRun.value) ElMessage.success(`预演完成：候选 ${t} 条`);
                    else ElMessage.success(`扫描完成：候选 ${t} 条，入库 ${a} 个`);
                    await loadPansouCfg();
                } else { ElMessage.error(r.detail || r.message || '扫描失败'); }
            } catch (e) { ElMessage.error('扫描失败: ' + e.message); }
            finally { pansouBusy.value = false; }
        };

        const testPansouConn = async () => {
            pansouBusy.value = true;
            try {
                const r = await (await fetch('/api/pansou/test', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        api_base: pansouCfg.api_base,
                        auth_user: pansouCfg.auth_user,
                        auth_pass: pansouCfg.auth_pass
                    })
                })).json();
                if (r.success && r.data) {
                    const d = r.data;
                    if (d.count > 0) {
                        ElMessage.success(`连接正常：${d.api_base} 搜到 ${d.count} 条`);
                    } else if (d.error) {
                        ElMessage.error(`连接失败：${d.error}`);
                    } else {
                        ElMessage.warning(`连接成功但没搜到结果（关键词「${d.keyword}」）`);
                    }
                } else { ElMessage.error(r.detail || r.message || '测试失败'); }
            } catch (e) { ElMessage.error('测试失败: ' + e.message); }
            finally { pansouBusy.value = false; }
        };

        const loadPansouResults = async () => {
            pansouBusy.value = true;
            try {
                const r = await (await fetch('/api/pansou/results')).json();
                if (r.success && r.data) {
                    pansouResults.value = r.data.results || [];
                    if (r.data.status) pansouStatus.value = r.data.status;
                    if (!pansouResults.value.length) ElMessage.info('还没有扫描结果');
                } else { ElMessage.error(r.detail || r.message || '加载失败'); }
            } catch (e) { ElMessage.error('加载失败: ' + e.message); }
            finally { pansouBusy.value = false; }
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
                    const d = r.data;
                    strmMode.value = d.mode;
                    strmModeEdit.value = d.mode;
                    externalBaseUrl.value = d.external_base_url || '';
                    strmUpload115.value = !!d.strm_upload_enabled;
                    strmUploadCidText.value = d.strm_upload_cid || '';
                    keepSource.value = d.cleanup_after_share !== undefined
                        ? !d.cleanup_after_share : true;
                    // 转存 / 整理配置（持久化回填）
                    if (d.target_cid) selectedTargetCid.value = [d.target_cid];
                    if (d.library_cid) selectedLibraryCid.value = [d.library_cid];
                    if (d.strm_upload_cid) selectedStrmUploadCid.value = [d.strm_upload_cid];
                    if (d.auto_organize !== undefined) autoOrganize.value = !!d.auto_organize;
                    if (d.share_as_folder !== undefined) shareAsFolder.value = !!d.share_as_folder;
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

        const strmSyncMsg = ref('');

        const syncStrmTo115 = async () => {
            try {
                loading.value = true;
                strmSyncMsg.value = '正在巡检本地 STRM 与 115 媒体库…';
                const r = await (await fetch('/api/strm/sync', { method: 'POST' })).json();
                if (r.success) {
                    const d = r.data || {};
                    const errs = (d.errors || []).join('；');
                    strmSyncMsg.value = errs
                        ? `巡检未执行：${errs}`
                        : `检查 ${d.checked}，补传 ${d.uploaded}，改名 ${d.renamed}，已存在 ${d.skipped}，失败 ${d.failed}`;
                    if (errs) ElMessage.warning(strmSyncMsg.value);
                    else if (d.uploaded || d.renamed) ElMessage.success(strmSyncMsg.value);
                    else ElMessage.info(strmSyncMsg.value);
                } else {
                    strmSyncMsg.value = '';
                    ElMessage.error('巡检失败');
                }
            } catch (e) {
                strmSyncMsg.value = '';
                ElMessage.error('巡检失败: ' + e.message);
            } finally { loading.value = false; }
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
                    const c = r.data.counts || {};
                    for (const k of CAT_ORDER) mediaCounts[k] = c[k] || 0;
                    mediaCounts.all = c.all || r.data.total || 0;
                    mediaTotal.value = r.data.total;
                }
            } catch (e) { console.error(e); }
            finally { loading.value = false; }
        };

        // 媒体聚合：tv 按 tmdb_id（缺省剧名）聚成一组（分集）；movie 按 tmdb_id（缺省剧名+年份）聚成一组（多源去重）
        // 每组一张代表海报，点开详情可切换集/源
        const pickBest = (a, b) => {
            const score = (x) => (x.poster_url ? 4 : 0) + (x.tmdb_id ? 2 : 0) + (x.identify_source === 'tmdb' ? 1 : 0) + (x.id || 0) * 0.0001;
            return score(b) > score(a) ? b : a;
        };
        const groupedMedia = computed(() => {
            const groups = [];
            const map = new Map();
            for (const m of mediaItems.value || []) {
                // 分集型分类（电视剧/综艺/动漫/动画片/纪录片）按集聚合；电影按多源聚合
                const isTv = isEpisodeCat(m.category);
                const gkey = (isTv ? 'ep-' : 'mv-') + (m.tmdb_id || ('name:' + (m.name || '') + (m.year ? '|' + m.year : '')));
                let g = map.get(gkey);
                if (!g) {
                    g = { key: gkey, isTv, representative: m, episodes: [] };
                    map.set(gkey, g);
                    groups.push(g);
                }
                g.episodes.push(m);
                g.representative = pickBest(g.representative, m);
            }
            for (const g of groups) {
                if (g.isTv) {
                    g.episodes.sort((a, b) => (a.season || 1) - (b.season || 1) || (a.episode || 0) - (b.episode || 0));
                    if (!g.representative.poster_url) {
                        const w = g.episodes.find(e => e.poster_url);
                        if (w) g.representative = w;
                    }
                } else {
                    // 电影多源按 id 倒序（最新在前）
                    g.episodes.sort((a, b) => (b.id || 0) - (a.id || 0));
                }
            }
            return groups;
        });

        const showMediaGroup = (g) => {
            const m = g.representative;
            if (g.episodes && g.episodes.length > 1) {
                selectedMedia.value = Object.assign({}, m, {
                    __episodes: g.episodes,
                    __episodeCount: g.episodes.length,
                    __isTv: g.isTv,
                });
            } else {
                selectedMedia.value = m;
            }
            mediaDialogVisible.value = true;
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
                    ElMessage.success(`已识别：${r.data.new}（${catLabel(r.data.category)}）`);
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
                const msg = (r.data && r.data.message) || r.message || '完成';
                r.success ? ElMessage.success(msg) : ElMessage.error(msg);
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

        // 重新按 TMDB genre 判定六分类（老数据只有电影/剧集两分类时用）
        const reclassifyMedia = async () => {
            try {
                await ElMessageBox.confirm('按 TMDB 类型重新判定媒体库分类（电影/电视剧/综艺/动漫/动画片/纪录片）？会逐条请求 TMDB，较慢。', '重新分类', { type: 'info' });
                loading.value = true;
                const r = await (await fetch('/api/media/scrape-all', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ limit: 200, reclassify: true })
                })).json();
                if (r.success) {
                    ElMessage.success(`重新分类完成：成功 ${r.data.ok}，未命中 ${r.data.fail}`);
                    loadMedia(); loadStats();
                }
            } catch (e) { if (e !== 'cancel') ElMessage.error('重新分类失败: ' + e.message); }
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

        const saveAiCfg = async (silent = false) => {
            try {
                loading.value = true;
                const r = await (await fetch('/api/ai/config', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ api_url: aiCfg.api_url, api_key: aiCfg.api_key || undefined, model: aiCfg.model })
                })).json();
                if (r.success) {
                    if (!silent) ElMessage.success('AI 配置已保存');
                    aiCfg.api_key = ''; loadAiCfg();
                } else if (!silent) {
                    ElMessage.error(r.detail || '保存失败');
                }
            } catch (e) { if (!silent) ElMessage.error('保存失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const loadAiModels = async () => {
            if (!aiCfg.api_url && !aiCfg.api_key) { ElMessage.warning('请先填写并保存 API URL / Key'); return; }
            try {
                loading.value = true;
                if (aiCfg.api_key) await saveAiCfg(true);
                const r = await (await fetch('/api/ai/models')).json();
                if (r.success) { aiModels.value = r.data; ElMessage.success(`拉取到 ${r.data.length} 个模型`); }
                else ElMessage.error(r.detail || '拉取失败');
            } catch (e) { ElMessage.error('拉取模型失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const testAi = async () => {
            try {
                loading.value = true;
                if (aiCfg.api_key || aiCfg.api_url || aiCfg.model) await saveAiCfg(true);
                const r = await (await fetch('/api/ai/test', { method: 'POST' })).json();
                const msg = (r.data && r.data.message) || r.message || '完成';
                r.success ? ElMessage.success(msg) : ElMessage.error(msg);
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
            // AI 改名已搬进设置侧栏：桌面展开侧栏，移动端打开抽屉，再展开 AI 卡
            if (isMobile.value) {
                drawerVisible.value = true;
            } else if (sidebarCollapsed.value) {
                sidebarCollapsed.value = false;
                syncSidebarClass();
            }
            fold.aiRun = true;
            loadAiCandidates();
        };

        // 快捷处理卡里的「转存/整理设置」按钮：定位到侧栏的转存与整理卡
        const openTransCfg = () => {
            if (isMobile.value) {
                drawerVisible.value = true;
            } else if (sidebarCollapsed.value) {
                sidebarCollapsed.value = false;
                syncSidebarClass();
            }
            fold.transCfg = true;
            nextTick(() => {
                const card = [...document.querySelectorAll('.card')].find(c =>
                    c.querySelector('h3')?.textContent.includes('转存与整理') && c.offsetParent !== null);
                if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
            });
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

        // ---------- 通用目录浏览选择器（懒加载 el-tree，选完回填 + 持久化） ----------
        const dirPicker = reactive({
            visible: false,
            loading: false,
            title: '选择目录',
            target: '',          // 选中后写回哪个字段
            targetCid: null,     // 当前已选 cid（回显）
            treeData: [],
            props: { label: 'label', children: 'children', isLeaf: 'leaf', value: 'cid' },
            currentNode: null,
        });
        // cid → 名称映射，用于回显选中目录的可读名（持久化到 localStorage）
        const CID_NAME_KEY = '115hub_cid_names';
        const cidNames = ref({});
        try { cidNames.value = JSON.parse(localStorage.getItem(CID_NAME_KEY) || '{}'); } catch (e) { cidNames.value = {}; }
        const rememberCidName = (cid, name) => {
            if (!cid) return;
            cidNames.value[cid] = name;
            try { localStorage.setItem(CID_NAME_KEY, JSON.stringify(cidNames.value)); } catch (e) { /* ignore */ }
        };
        const cidLabel = (cid) => cid ? (cidNames.value[cid] || cid) : '';

        const loadDirChildren = async (cid) => {
            try {
                const r = await (await fetch('/api/directories?cid=' + encodeURIComponent(cid || '0'))).json();
                if (!r.success) return [];
                return (r.data || []).map(d => ({
                    cid: String(d.cid), label: d.n || d.name || '(未命名)',
                    leaf: false,  // 115 目录下都可能还有子目录，统一懒加载
                }));
            } catch (e) { return []; }
        };
        const dirTreeLoad = async (node, resolve) => {
            const cid = (node && node.data) ? node.data.cid : '0';
            const children = await loadDirChildren(cid);
            resolve(children);
        };
        const openDirPicker = (target, currentCid, title) => {
            if (!authStatus.logged_in) { ElMessage.warning('请先登录 115 账号'); return; }
            dirPicker.target = target;
            dirPicker.targetCid = currentCid || null;
            dirPicker.title = title || '选择目录';
            dirPicker.currentNode = null;
            dirPicker.visible = true;
        };
        const onDirNodeClick = (data) => { dirPicker.currentNode = data; };
        const confirmDirPicker = async () => {
            const n = dirPicker.currentNode;
            if (!n) { ElMessage.warning('请选择一个目录'); return; }
            rememberCidName(n.cid, n.label);
            if (['targetCid','libraryCid','strmUploadCid'].includes(dirPicker.target)) suppressDirty = 1;
            applyPickedDir(dirPicker.target, n.cid, n.label);
            dirPicker.visible = false;
        };

        // 选中目录后写回对应字段（target: targetCid / libraryCid / strmUploadCid / libLibraryCid / libSource）
        const applyPickedDir = (target, cid, name) => {
            if (target === 'targetCid') { selectedTargetCid.value = cid ? [cid] : null; persistTransCfg('target_cid', cid || ''); }
            else if (target === 'libraryCid') { selectedLibraryCid.value = cid ? [cid] : null; persistTransCfg('library_cid', cid || ''); }
            else if (target === 'strmUploadCid') { selectedStrmUploadCid.value = cid ? [cid] : null; persistTransCfg('strm_upload_cid', cid || ''); }
            else if (target === 'libLibraryCid') { libLibraryCid.value = cid; libCfgDirty.value = true; }
            else if (target === 'libSource') {
                const lines = (libSources.value || '').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
                if (!lines.includes(cid)) { libSources.value = [...lines, cid].join('\n'); libCfgDirty.value = true; }
            }
        };

        // 清空转存目录 A（立即落库，不等保存按钮）
        const clearTargetCid = async () => {
            suppressDirty = 1;  // 立即存，不标脏
            selectedTargetCid.value = null;
            try {
                await fetch('/api/strm/mode', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ target_cid: '' })
                });
                ElMessage.success('已清空转存目录，恢复根目录');
            } catch (e) { /* ignore */ }
        };

        // 持久化转存/整理配置到后端 settings（去抖）
        let persistTimer = null;
        const persistTransCfg = (key, val) => {
            clearTimeout(persistTimer);
            persistTimer = setTimeout(async () => {
                try { await fetch('/api/strm/mode', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ [key]: val }) }); }
                catch (e) { /* ignore */ }
            }, 300);
        };
        // 配置改动标脏，点💾保存按钮时一次性提交（开关改动不再自动存，避免刷新丢失无感知）
        const transCfgDirty = ref(false);
        const cfgLoaded = ref(false);
        let suppressDirty = 0; // 选目录时即时存，watch 不标脏
        watch([autoOrganize, shareAsFolder, keepSource, strmUpload115, selectedTargetCid, selectedLibraryCid, selectedStrmUploadCid], () => {
            if (!cfgLoaded.value) return;
            if (suppressDirty > 0) { suppressDirty--; return; }
            transCfgDirty.value = true;
        });
        // 整理分享配置：改动即自动落库（debounce 800ms），同时标脏供 UI 提示
        let libCfgSaveTimer = null;
        watch([libSources, libLibraryCid, libDryRun, libDeleteAfter, libDirTemplate, libEpisodeTemplate, libMovieTemplate], () => {
            if (!cfgLoaded.value) return;
            libCfgDirty.value = true;
            clearTimeout(libCfgSaveTimer);
            libCfgSaveTimer = setTimeout(async () => {
                const ok = await saveLibraryCfgSilent();
                if (ok) libCfgDirty.value = false;
            }, 800);
        });
        const cidOf = (v) => (Array.isArray(v) && v.length) ? v[v.length - 1] : '';
        const saveTransCfg = async () => {
            try {
                loading.value = true;
                const body = {
                    target_cid: cidOf(selectedTargetCid.value),
                    library_cid: cidOf(selectedLibraryCid.value),
                    auto_organize: autoOrganize.value ? '1' : '0',
                    share_as_folder: shareAsFolder.value ? '1' : '0',
                    cleanup_after_share: keepSource.value ? '0' : '1',
                    strm_upload_enabled: strmUpload115.value,
                };
                if (strmUpload115.value) body.strm_upload_cid = cidOf(selectedStrmUploadCid.value);
                const r = await (await fetch('/api/strm/mode', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })).json();
                if (r.success) { transCfgDirty.value = false; ElMessage.success('转存/整理配置已保存'); }
                else ElMessage.error('保存失败');
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
            finally { loading.value = false; }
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
            await loadLibraryCfg();
            if (authStatus.logged_in) await loadDirectoryTree();
            if (authStatus.logged_in) loadMyShares();
            await loadVioMonitor();
            await loadPansouCfg();
            cfgLoaded.value = true;   // 配置回填完成，放开 watch 自动持久化
            syncSidebarClass();
            setInterval(loadStats, 10000);
        });

        return {
            activeTab, goTab, loading, isMobile, fold, toggleFold, themeDark, toggleTheme,
            sidebarCollapsed, drawerVisible, toggleSidebar, openDrawer,
            authStatus, userName, stats, statsCollapsed,
            qrcodeImage, qrcodeStatus, qrcodeMessage, qrcodeStatusText, qrcodeStatusType,
            cookieInput,
            pasteText, selectedTargetCid, directoryTree, autoOrganize, selectedLibraryCid, recentLinks,
            shareAsFolder, keepSource, strmUpload115, selectedStrmUploadCid,
            // 通用目录浏览选择器
            dirPicker, cidLabel, openDirPicker, onDirNodeClick, confirmDirPicker, dirTreeLoad,
            transCfgDirty, saveTransCfg,
            links, totalLinks, currentPage, pageSize, filterStatus, linkSelection, mobileChecked,
            strmFiles, strmMode, strmModeEdit, externalBaseUrl, strmUploadCidText,
            mediaItems, mediaCategory, mediaKeyword, mediaCounts, mediaTotal,
            groupedMedia,
            CAT_LABELS, CAT_ORDER, catLabel, isEpisodeCat,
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
            strmSyncMsg, syncStrmTo115,
            playLink, playLinkByName, openPlayer, closePlayer,
            playerVisible, playerUrl, playerTitle,
            loadMedia, scanMedia, showMediaDetail, showMediaGroup, playMedia, removeMedia, aiRenameOne,
            scrapeMediaOne, scrapeAllMedia, reclassifyMedia, loadTmdbCfg, saveTmdbCfg, testTmdb,
            saveDavServer, saveDavEnabled, addDavConn, removeDavConn, testDavConn, browseDavConn, browseDavPath, parentPath, joinDavPath, downloadDavFile,
            saveAiCfg, loadAiModels, testAi, loadAiCandidates, runAiRename, openAiTab, openTransCfg,
            getStatusType, getStatusText, getAuditType, getAuditText,
            formatFileSize, shortLink, copyShareLink, copyText,
            // 模块 B / C
            libSources, libLibraryCid, libDryRun, libDeleteAfter, libResult, libCfgDirty, runLibrary,
            libDirTemplate, libEpisodeTemplate, libMovieTemplate,
            loadLibraryCfg, saveLibraryCfg, clearTargetCid,
            cleanupDryRun, cleanupExpiredToo, cleanupResult, myShares, runCleanup, loadMyShares,
            vioMonitorEnabled, vioMonitorInterval, vioMonitorStatus,
            loadVioMonitor, saveVioMonitor, scanViolationsNow,
            autoCancelShares, saveAutoCancel,
            // 盘搜监控
            pansouCfg, pansouStatus, pansouResults, pansouBusy, pansouDryRun,
            pansouKeywordsText, pansouBlacklistText, pansouWhitelistText, pansouFormatsText,
            pansouStrategyHint, pansouStatusType,
            loadPansouCfg, savePansouCfg, scanPansouNow, loadPansouResults, testPansouConn,
            stateText, stateTagType, shareTagType, shareTagText,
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
