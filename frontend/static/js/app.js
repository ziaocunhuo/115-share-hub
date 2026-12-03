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
const foldDef = { quick: true, recent: false, strmMode: false, strmList: false, davSrv: true, davConn: false, aiCenter: false, aiRenameBox: false, playSource: false, qqCfg: false, login: false, linkList: true, libOrg: false, cleanup: false, transCfg: false, pansouCfg: false, diskClean: false };
// 侧栏分组：同类型的卡收进一个折叠组（组级折叠），组内卡片仍各自折叠
const GROUP_KEY = '115hub_groups';
const groupDef = { acct: true, ingest: true, play: false, ai: false, monitor: false, storage: false, data: false };

const app = createApp({
    setup() {
        // ---------- 基础 ----------
        const activeTab = ref('media');
        const goTab = (name) => {
            activeTab.value = name;
            drawerVisible.value = false;   // 移动抽屉打开时切页，顺手收起
            window.scrollTo({ top: 0, behavior: 'smooth' });
            // 聊天视图：进入时刷新，QQ 侧消息并入同一会话后可及时看到
            if (name === 'chat' && !chatBusy.value) loadChatHistory();
        };
        const loading = ref(false);
        // 内嵌视频播放器：避免顶层跳转触发 115 CDN 的 Content-Disposition: attachment 强制下载
        const playerVisible = ref(false);
        const playerUrl = ref('');
        const playerTitle = ref('');
        // ---- 播放历史 / 断点续播 ----
        const videoEl = ref(null);
        const playerMediaId = ref(null);   // 当前播放对应的 media_items.id（无则不计历史）
        const playerResume = ref(0);       // 本次要跳转到的秒数
        const epGridEl = ref(null);
        let _lastReportAt = 0;
        const openPlayer = (title, url, opts = {}) => {
            playerTitle.value = title || '播放';
            playerUrl.value = url;
            playerMediaId.value = opts.mediaId || null;
            playerResume.value = opts.resume || 0;
            _lastReportAt = 0;
            playerVisible.value = true;
        };
        const closePlayer = () => {
            playerVisible.value = false;
            playerUrl.value = '';   // 清空 src 让浏览器停止加载/发声
        };
        const reportProgress = () => {
            const v = videoEl.value;
            if (!playerMediaId.value || !v) return;
            const pos = Number(v.currentTime) || 0;
            const dur = Number(v.duration) || 0;
            if (pos <= 0) return;
            fetch('/api/play/history', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ media_id: playerMediaId.value, position: pos, duration: dur }),
                keepalive: true,
            }).catch(() => {});
            _lastReportAt = Date.now();
        };
        const onVideoLoaded = () => {
            const v = videoEl.value;
            if (v && playerResume.value > 0) v.currentTime = playerResume.value;
            playerResume.value = 0;
        };
        const onVideoTimeUpdate = () => {
            if (Date.now() - _lastReportAt >= 10000) reportProgress();
        };
        const flushProgress = () => { reportProgress(); };
        const onVideoEnded = () => {
            const v = videoEl.value;
            if (!playerMediaId.value || !v) return;
            const dur = Number(v.duration) || 0;
            fetch('/api/play/history', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ media_id: playerMediaId.value, position: dur, duration: dur }),
                keepalive: true,
            }).catch(() => {});
        };
        const onPlayerClosed = () => {
            reportProgress();
            playerMediaId.value = null;
            playerResume.value = 0;
            playerUrl.value = '';
            loadHistory();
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
        // 移动端用同一份侧栏滑出（不再复制一份 HTML 进 el-drawer）
        watch(drawerVisible, (v) => {
            document.body.classList.toggle('sb-drawer-open', !!v && window.innerWidth <= 1024);
        });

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
        // 旧版把「AI 配置」和「TMDB」分成两张卡（aiCfg / tmdbCfg），现在合成「AI 中心」（aiCenter）
        if (savedFold.aiCfg || savedFold.tmdbCfg) fold.aiCenter = true;
        delete fold.aiCfg; delete fold.tmdbCfg;
        // 旧版「AI 改名」是独立卡片（aiRun），现已并进 AI 中心内的改名区块（aiRenameBox）
        if (savedFold.aiRun) fold.aiRenameBox = true;
        delete fold.aiRun;
        const toggleFold = (k) => {
            fold[k] = !fold[k];
            localStorage.setItem(FOLD_KEY, JSON.stringify(fold));
        };
        // 分组折叠（默认：账号与远程、入库与整理展开，其余收起）
        let savedGroup = {};
        try { savedGroup = JSON.parse(localStorage.getItem(GROUP_KEY) || '{}'); } catch (e) { savedGroup = {}; }
        const groupOpen = reactive({ ...groupDef, ...savedGroup });
        const toggleGroup = (k) => {
            groupOpen[k] = !groupOpen[k];
            localStorage.setItem(GROUP_KEY, JSON.stringify(groupOpen));
        };

        // ---------- 登录态 ----------
        const authStatus = reactive({ logged_in: false, user: null });
        const userName = computed(() => {
            const u = authStatus.user;
            if (!u) return '已登录';
            return u.user_name || u.userkey || '已登录';
        });

        // ---------- 统计 ----------
        const stats = reactive({ total: 0, pending: 0, saved: 0, shared: 0, completed: 0, failed: 0, media_movie: 0, media_tv: 0, media_total: 0, media_episodes: 0, media_counts: {}, media_episode_counts: {} });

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
        const ownShareTransfer = ref(false);     // 用自己的分享（转存）：关=不转存，直出 STRM
        const strmProbeEnabled = ref(true);      // STRM 失效巡检开关
        const strmProbeIntervalMin = ref(60);    // 巡检间隔（分钟）
        const strmProbeBusy = ref(false);
        const strmProbeMsg = ref('');
        // ---------- 本地临时文件清理 + 直链缓存 ----------
        const diskBusy = ref(false);
        const diskMsg = ref('');
        const diskInfo = ref(null);
        const diskEnabled = ref(true);
        const diskIntervalHour = ref(6);
        const diskUploadKeep = ref(24);
        const diskLogMaxMb = ref(10);
        const diskCloudTmp = ref(false);
        const playCacheEnabled = ref(true);
        const playCacheInfo = ref(null);
        // 网盘暂存区里有没有可清理的残留（有就高亮提示）
        const hasCloudTmp = computed(() => {
            const c = diskInfo.value && diskInfo.value.cloud_tmp;
            return !!(c && (c.entries || 0) > 0 && !c.error);
        });
        const diskInfoCleanable = computed(() => {
            const d = diskInfo.value;
            if (!d) return '—';
            const c = d.cloud_tmp || {};
            const n = (d.uploads.bytes || 0) + (d.strm.orphan_bytes || 0)
                + (c.bytes || 0);
            return humanSize(n);
        });
        // 磁盘用量用 0 B 而不是 '-'（'-' 是"未知"，这里 0 是确定的）
        const humanSize = (bytes) => {
            const n = Number(bytes) || 0;
            if (n <= 0) return '0 B';
            const units = ['B', 'KB', 'MB', 'GB', 'TB'];
            let size = n, u = 0;
            while (size >= 1024 && u < units.length - 1) { size /= 1024; u++; }
            return (u === 0 ? size.toFixed(0) : size.toFixed(1)) + ' ' + units[u];
        };
        const recentLinks = ref([]);

        // ---------- 追剧日历 ----------
        const dramaList = ref([]);
        const dramaBusy = ref(false);
        const dramaNewTitle = ref('');
        const dramaNewSeason = ref(1);
        const dramaNewWeekday = ref(null);
        const dramaNewTotal = ref(null);
        const dramaNotify = ref(true);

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
        // 集数口径：分类 is 作品数，这里单独存「实际集数」，给电视剧 tab 显示「12 集」
        const mediaEpisodes = reactive({ movie: 0, tv: 0, variety: 0, anime: 0, cartoon: 0, doc: 0, all: 0 });
        const mediaTotal = ref(0);
        const statsCollapsed = ref(window.innerWidth < 768);  // 移动端统计卡默认收起，给海报墙让位
        const mediaDialogVisible = ref(false);
        const selectedMedia = ref(null);

        // ---------- 播放历史 ----------
        const historyList = ref([]);
        const historyBusy = ref(false);
        const historyResume = ref({});   // media_id -> {position, duration}
        const HISTORY_RESUME_TAIL = 30;  // 距结尾 30 秒内视为看完，下次从头播
        const loadHistory = async () => {
            try {
                historyBusy.value = true;
                const r = await (await fetch('/api/play/history')).json();
                if (r.success) {
                    historyList.value = (r.data && r.data.items) || [];
                    const resume = {};
                    for (const h of historyList.value) {
                        for (const e of (h.episode_rows || [])) {
                            resume[e.media_id] = { position: e.position_sec || 0, duration: e.duration_sec || 0 };
                        }
                    }
                    historyResume.value = resume;
                }
            } catch (e) { console.error('加载播放历史失败', e); }
            finally { historyBusy.value = false; }
        };
        const fmtPlayedAt = (s) => {
            if (!s) return '';
            const m = String(s).match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/);
            return m ? `${m[2]}-${m[3]} ${m[4]}:${m[5]}` : String(s);
        };
        const historyMeta = (h) => {
            const t = fmtPlayedAt(h.last_played_at);
            if (h.is_tv && Number(h.episode) > 0) {
                const sd = Number(h.season_count) > 1 ? 'S' + Math.max(1, Number(h.season) || 1) : '';
                return `上次看到 ${sd}E${String(h.episode).padStart(2, '0')}${t ? ' · ' + t : ''}`;
            }
            return `上次播放${t ? ' · ' + t : ''}`;
        };
        const openHistory = async (h) => {
            try {
                historyBusy.value = true;
                const r = await (await fetch(`/api/media/work?work_key=${encodeURIComponent(h.work_key)}`)).json();
                const eps = (r.success && r.data && r.data.items) || [];
                if (!eps.length) {
                    ElMessage.warning('该作品的媒体条目已不在库中');
                    return;
                }
                const isTv = isEpisodeCat(h.category);
                let rep = eps[0];
                for (const e of eps) rep = pickBest(rep, e);
                if (isTv) {
                    eps.sort((a, b) => (a.season || 1) - (b.season || 1) || (a.episode || 0) - (b.episode || 0));
                    if (!rep.poster_url) {
                        const w = eps.find(e => e.poster_url);
                        if (w) rep = w;
                    }
                } else {
                    eps.sort((a, b) => (a.episode || 0) - (b.episode || 0) || (b.id || 0) - (a.id || 0));
                }
                const recentId = historyResume.value[h.media_id] ? h.media_id
                    : ((h.episode_rows && h.episode_rows[0]) ? h.episode_rows[0].media_id : h.media_id);
                // 历史里记录的最近播放集若已在库中，优先用它高亮
                const recent = eps.find(e => e.id === recentId) ? recentId : null;
                if (isTv) decorateEpisodes(eps);
                selectedMedia.value = Object.assign({}, rep, {
                    __episodes: eps.length > 1 ? eps : null,
                    __episodeCount: eps.length,
                    __isTv: isTv,
                    __recentMediaId: recent,
                });
                mediaDialogVisible.value = true;
                if (recent) {
                    setTimeout(() => {
                        const el = epGridEl.value && epGridEl.value.querySelector('.recent-ep');
                        if (el) el.scrollIntoView({ block: 'center', behavior: 'smooth' });
                    }, 300);
                }
            } catch (e) { ElMessage.error('打开失败: ' + e.message); }
            finally { historyBusy.value = false; }
        };
        const removeHistory = async (h) => {
            try {
                await ElMessageBox.confirm(
                    `移除《${h.name}》的全部播放历史？媒体库与网盘文件不受影响。`,
                    '移除播放历史', { type: 'warning', confirmButtonText: '移除', cancelButtonText: '取消' });
            } catch (e) { return; }
            try {
                const r = await (await fetch(`/api/play/history/work?work_key=${encodeURIComponent(h.work_key)}`,
                    { method: 'DELETE' })).json();
                if (r.success) { ElMessage.success('已移除'); loadHistory(); }
            } catch (e) { ElMessage.error('移除失败: ' + e.message); }
        };
        const clearHistory = async () => {
            try {
                await ElMessageBox.confirm('清空全部播放历史？媒体库与网盘文件不受影响。',
                    '清空播放历史', { type: 'warning', confirmButtonText: '清空', cancelButtonText: '取消' });
            } catch (e) { return; }
            try {
                const r = await (await fetch('/api/play/history', { method: 'DELETE' })).json();
                if (r.success) { ElMessage.success('已清空'); loadHistory(); }
            } catch (e) { ElMessage.error('清空失败: ' + e.message); }
        };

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
        const aiCfg = reactive({ api_url: '', api_key: '', api_key_masked: '', model: '', chat_model: '' });
        const aiModels = ref([]);
        const aiCandidates = ref([]);
        const aiSelection = ref([]);
        const aiResults = ref([]);
        const aiStatusFilter = ref('completed');

        // ---------- TMDB ----------
        const tmdbCfg = reactive({ api_key: '', api_key_masked: '', proxy: '', language: 'zh-CN', enabled: false, api_key_set: false });

        // ---------- 播放来源 ----------
        const playSource = ref('auto');
        const playSourceOptions = ref([]);
        const PLAY_SOURCE_HINTS = {
            auto: '依次尝试：自己的分享 → 原分享 → 重建分享 → 自有网盘文件，哪个能用用哪个。',
            original: '优先用添加时那条原链接取链（原分享还活着时走它）。',
            mine: '优先用自己转存后生成的分享取链（原链接失效时走它）。',
        };
        const playSourceLabel = computed(() => {
            const opt = playSourceOptions.value.find(o => o.value === playSource.value);
            return opt ? opt.label : '自动（按可用性依次尝试）';
        });
        const playSourceHint = computed(() => PLAY_SOURCE_HINTS[playSource.value] || '');

        // ---------- AI 助手聊天 ----------
        const chatMessages = ref([]);
        const chatInput = ref('');
        const chatBusy = ref(false);
        const chatSessionId = ref('web:default');
        const chatListEl = ref(null);
        // 对话专用模型：空 = 跟随「AI 中心」默认模型
        const chatModel = ref('');

        // ---------- QQ 机器人 ----------
        const qqStatus = reactive({ bound: false, connected: false, bot_appid: '', owner_openid: '', last_error: '', last_message_at: '' });
        const qqQrcode = ref('');
        const qqQrcodeStatus = ref('');
        const qqQrcodeMessage = ref('');
        const qqTaskId = ref('');
        const qqBusy = ref(false);
        let qqCheckInterval = null;
        const qqQrcodeStatusText = computed(() => {
            const map = { waiting: '等待扫码', scanned: '已扫码，请在手机上确认', done: '绑定成功', expired: '二维码已过期', error: '绑定失败', failed: '绑定失败' };
            return qqQrcodeMessage.value || map[qqQrcodeStatus.value] || '';
        });
        const qqQrcodeStatusType = computed(() => {
            const map = { waiting: 'info', scanned: 'warning', done: 'success', expired: 'danger', error: 'danger', failed: 'danger' };
            return map[qqQrcodeStatus.value] || 'info';
        });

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
                    if (d.own_share_transfer !== undefined) ownShareTransfer.value = !!d.own_share_transfer;
                    if (d.strm_probe_enabled !== undefined) strmProbeEnabled.value = !!d.strm_probe_enabled;
                    if (d.strm_probe_interval) strmProbeIntervalMin.value = Math.max(10, Math.round(Number(d.strm_probe_interval) / 60));
                }
            } catch (e) { /* ignore */ }
        };

        const saveStrmMode = async () => {
            try {
                loading.value = true;
                const body = { mode: strmModeEdit.value, external_base_url: externalBaseUrl.value,
                               strm_upload_enabled: strmUpload115.value,
                               strm_probe_enabled: strmProbeEnabled.value,
                               strm_probe_interval: Math.max(600, (Number(strmProbeIntervalMin.value) || 60) * 60) };
                const r = await (await fetch('/api/strm/mode', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                })).json();
                if (r.success) { ElMessage.success('已保存'); strmMode.value = strmModeEdit.value; loadStrmMode(); }
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
            finally { loading.value = false; }
        };

        const probeStrmNow = async () => {
            try {
                strmProbeBusy.value = true;
                strmProbeMsg.value = '正在探活「不转存」入库的 STRM…';
                const r = await (await fetch('/api/strm/probe?repair=false', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
                })).json();
                if (r.success) {
                    const d = r.data || {};
                    const msg = `巡检完成：检查 ${d.checked || 0}，存活 ${d.alive || 0}，失效 ${d.dead || 0}`;
                    strmProbeMsg.value = (d.messages && d.messages.length) ? msg + ' · ' + d.messages.join('; ') : msg;
                    if (d.dead) ElMessage.warning(strmProbeMsg.value);
                    else ElMessage.success(strmProbeMsg.value);
                } else {
                    strmProbeMsg.value = r.message || '巡检失败';
                    ElMessage.error(strmProbeMsg.value);
                }
            } catch (e) {
                strmProbeMsg.value = '巡检失败: ' + e.message;
                ElMessage.error(strmProbeMsg.value);
            } finally { strmProbeBusy.value = false; }
        };

        // ---------- 本地临时文件清理 ----------
        const loadDiskInfo = async () => {
            try {
                diskBusy.value = true;
                const r = await (await fetch('/api/cleanup/info')).json();
                if (r.success && r.data) {
                    const d = r.data;
                    diskInfo.value = d;
                    diskEnabled.value = !!d.enabled;
                    diskIntervalHour.value = Math.max(1, Math.round((d.interval || 21600) / 3600));
                    diskUploadKeep.value = d.upload_keep_hours || 24;
                    diskLogMaxMb.value = d.log_max_mb || 10;
                    diskCloudTmp.value = !!(d.cloud_tmp && d.cloud_tmp.enabled);
                }
            } catch (e) {
                diskMsg.value = '读取统计失败: ' + e.message;
            } finally { diskBusy.value = false; }
        };

        const saveDiskSettings = async () => {
            try {
                diskBusy.value = true;
                const body = {
                    enabled: diskEnabled.value,
                    interval: Math.max(1, diskIntervalHour.value || 6) * 3600,
                    upload_keep_hours: diskUploadKeep.value || 24,
                    log_max_mb: diskLogMaxMb.value || 10,
                    cloud_tmp: diskCloudTmp.value
                };
                const r = await (await fetch('/api/cleanup/settings', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                })).json();
                if (r.success) {
                    if (r.data && r.data.info) diskInfo.value = r.data.info;
                    ElMessage.success('清理设置已保存');
                } else {
                    ElMessage.error(r.detail || r.message || '保存失败');
                }
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
            finally { diskBusy.value = false; }
        };

        const runDiskClean = async (dry) => {
            try {
                diskBusy.value = true;
                if (!dry) {
                    const willCloud = diskCloudTmp.value;
                    try {
                        await ElMessageBox.confirm(
                            '将删除超期的上传/导出文件、不被任何记录引用的孤儿 STRM，并截断超限日志。'
                            + (willCloud
                                ? '\n\n⚠️ 已开启「清理 115 网盘暂存区」：还会删除转存落点里未被媒体库引用的残留副本（不可恢复）。'
                                : '\n\n仅清理本地，不动 115 网盘文件。'),
                            willCloud ? '确认清理（含 115 网盘暂存区）' : '确认清理本地临时文件',
                            { type: 'warning', confirmButtonText: '清理', cancelButtonText: '取消' });
                    } catch (e) { return; }
                }
                const r = await (await fetch('/api/cleanup/run?dry_run=' + (dry ? 'true' : 'false'), {
                    method: 'POST'
                })).json();
                if (r.success) {
                    const d = r.data || {};
                    const cloud = d.cloud_tmp || {};
                    const cloudText = cloud.would_delete
                        ? ` / 网盘暂存可删 ${cloud.would_delete} 条 ${humanSize(cloud.would_bytes)}`
                        : (cloud.deleted
                            ? ` / 网盘暂存 ${cloud.deleted} 条 ${humanSize(cloud.bytes)}`
                            : (cloud.skipped ? '' : ' / 网盘暂存 0'));
                    diskMsg.value = (dry
                        ? `预演：可释放 ${d.total_freed_text || '0 B'}（uploads ${d.uploads.deleted} 个 / STRM ${d.strm_orphan.deleted} 个 / 日志 ${d.logs.handled.length} 个${cloudText}）`
                        : `已清理：释放 ${d.total_freed_text || '0 B'}（uploads ${d.uploads.deleted} 个 / STRM ${d.strm_orphan.deleted} 个 / 日志 ${d.logs.handled.length} 个${cloudText}）`);
                    ElMessage.success(diskMsg.value);
                    await loadDiskInfo();
                } else {
                    diskMsg.value = r.detail || r.message || '清理失败';
                    ElMessage.error(diskMsg.value);
                }
            } catch (e) {
                diskMsg.value = '清理失败: ' + e.message;
                ElMessage.error(diskMsg.value);
            } finally { diskBusy.value = false; }
        };

        const loadPlayCache = async () => {
            try {
                const r = await (await fetch('/api/play/cache')).json();
                if (r.success) playCacheInfo.value = r.data;
            } catch (e) { /* 静默 */ }
        };

        const savePlayCache = async () => {
            try {
                const r = await (await fetch('/api/play/cache', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled: playCacheEnabled.value })
                })).json();
                if (r.success) ElMessage.success(playCacheEnabled.value ? '直链缓存已开启' : '直链缓存已关闭');
                await loadPlayCache();
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
        };

        const clearPlayCache = async () => {
            try {
                diskBusy.value = true;
                const r = await (await fetch('/api/play/cache', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ clear: true })
                })).json();
                if (r.success) { ElMessage.success('直链缓存已清空'); await loadPlayCache(); }
            } catch (e) { ElMessage.error('清空失败: ' + e.message); }
            finally { diskBusy.value = false; }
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

        // ---------- 追剧日历 ----------
        // 追剧进度百分比（当前集 / 总集数），卡片里的细进度条用
        const dramaPct = (d) => {
            const total = Number(d && d.total_episodes) || 0;
            if (!total) return 0;
            const cur = Number(d.current_episode) || 0;
            return Math.max(0, Math.min(100, Math.round((cur / total) * 100)));
        };
        const loadDrama = async () => {
            try {
                dramaBusy.value = true;
                const r = await (await fetch('/api/drama/list')).json();
                if (r.success) dramaList.value = (r.data && r.data.items) || [];
            } catch (e) { console.error('加载追剧失败:', e); }
            finally { dramaBusy.value = false; }
        };

        const loadDramaNotify = async () => {
            try {
                const r = await (await fetch('/api/drama/notify')).json();
                if (r.success && r.data) dramaNotify.value = !!r.data.enabled;
            } catch (e) { console.error('加载新集通知开关失败:', e); }
        };

        const saveDramaNotify = async () => {
            try {
                const r = await (await fetch('/api/drama/notify', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled: !!dramaNotify.value }),
                })).json();
                if (r.success) ElMessage.success(dramaNotify.value ? '已开启新集通知' : '已关闭新集通知');
                else ElMessage.error(r.detail || '保存失败');
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
        };

        const addDrama = async () => {
            const title = (dramaNewTitle.value || '').trim();
            if (!title) { ElMessage.warning('请先输入作品名'); return; }
            try {
                dramaBusy.value = true;
                const body = { title, season: Number(dramaNewSeason.value) || 1 };
                if (dramaNewWeekday.value) body.update_weekday = Number(dramaNewWeekday.value);
                if (dramaNewTotal.value) body.total_episodes = Number(dramaNewTotal.value);
                const r = await (await fetch('/api/drama/add', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                })).json();
                if (r.success) {
                    ElMessage.success(`已加入追剧：${title}`);
                    dramaNewTitle.value = '';
                    dramaNewTotal.value = null;
                    dramaNewWeekday.value = null;
                    await loadDrama();
                } else {
                    ElMessage.error(r.message || r.detail || '添加失败');
                }
            } catch (e) { ElMessage.error('添加失败: ' + e.message); }
            finally { dramaBusy.value = false; }
        };

        const checkDrama = async (d) => {
            try {
                d._busy = true;
                const r = await (await fetch(`/api/drama/${d.id}/check`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
                })).json();
                if (r.success) {
                    const res = r.data || {};
                    const text = res.message || '';
                    if (res.found) ElMessage.success(text || '发现新集');
                    else ElMessage.info(text || '检查完成');
                } else {
                    ElMessage.error(r.message || r.detail || '检查失败');
                }
                await loadDrama();
            } catch (e) { ElMessage.error('检查失败: ' + e.message); }
            finally { d._busy = false; }
        };

        const toggleDrama = async (d) => {
            try {
                d._busy = true;
                const next = d.status === 'paused' ? 'active' : 'paused';
                const r = await (await fetch(`/api/drama/${d.id}/update`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ status: next })
                })).json();
                if (r.success) {
                    ElMessage.success(next === 'paused' ? '已暂停追剧' : '已恢复追剧');
                    await loadDrama();
                } else ElMessage.error(r.message || r.detail || '操作失败');
            } catch (e) { ElMessage.error('操作失败: ' + e.message); }
            finally { d._busy = false; }
        };

        const refreshDrama = async (d) => {
            try {
                d._busy = true;
                const r = await (await fetch(`/api/drama/${d.id}/refresh`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
                })).json();
                if (r.success) {
                    const res = r.data || {};
                    ElMessage.success(res.message || '播出日期已刷新');
                    await loadDrama();
                } else ElMessage.error(r.message || r.detail || '刷新失败');
            } catch (e) { ElMessage.error('刷新失败: ' + e.message); }
            finally { d._busy = false; }
        };

        const removeDrama = async (d) => {
            try {
                await ElMessageBox.confirm(
                    `从追剧日历移除「${d.title}」？\n只删除追剧配置，已入库的媒体、分享与网盘文件都不动。`,
                    '确认移除', { type: 'warning', confirmButtonText: '移除', cancelButtonText: '取消' });
            } catch (e) { return; }
            try {
                d._busy = true;
                const r = await (await fetch(`/api/drama/${d.id}`, { method: 'DELETE' })).json();
                if (r.success) { ElMessage.success('已移除'); await loadDrama(); }
                else ElMessage.error(r.message || r.detail || '移除失败');
            } catch (e) { ElMessage.error('移除失败: ' + e.message); }
            finally { d._busy = false; }
        };

        // 卡片上的「每周几更新」标签：点开选周几，0 = 不指定（交给 TMDB）
        const setDramaWeekday = async (d, weekday) => {
            const body = { update_weekday: weekday ? Number(weekday) : null };
            try {
                d._busy = true;
                const r = await (await fetch(`/api/drama/${d.id}/update`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                })).json();
                if (r.success) {
                    const wd = Number(weekday) || 0;
                    ElMessage.success(wd ? `已设为每周${['一','二','三','四','五','六','日'][wd-1]}更新` : '已改为按 TMDB 官方日期更新');
                    await loadDrama();
                } else ElMessage.error(r.message || r.detail || '设置失败');
            } catch (e) { ElMessage.error('设置失败: ' + e.message); }
            finally { d._busy = false; }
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
        const mediaSuggest = ref([]);      // 搜索无结果时的相近作品推荐
        const suggestBusy = ref(false);
        const loadSuggest = async (kw) => {
            mediaSuggest.value = [];
            if (!kw) return;
            try {
                suggestBusy.value = true;
                const qs = new URLSearchParams({ q: kw, limit: 8 });
                const r = await (await fetch(`/api/media/suggest?${qs}`)).json();
                if (r.success) mediaSuggest.value = r.data.items || [];
            } catch (e) { console.error(e); }
            finally { suggestBusy.value = false; }
        };
        const pickSuggest = async (s) => {
            mediaKeyword.value = s.name;
            await loadMedia();
        };

        const loadMedia = async () => {
            try {
                loading.value = true;
                const params = new URLSearchParams();
                if (mediaCategory.value) params.append('category', mediaCategory.value);
                if (mediaKeyword.value) params.append('keyword', mediaKeyword.value);
                // 取全量：后端默认 limit=500 按行截断，1008 行只覆盖 25 部作品。
                // gzip 后全量约 30KB，比漏掉作品划算。
                params.append('limit', 100000);
                const r = await (await fetch(`/api/media/list?${params}`)).json();
                if (r.success) {
                    mediaItems.value = r.data.items;
                    const c = r.data.counts || {};
                    for (const k of CAT_ORDER) mediaCounts[k] = c[k] || 0;
                    mediaCounts.all = c.all || r.data.total || 0;
                    const ep = r.data.episodes || {};
                    for (const k of CAT_ORDER) mediaEpisodes[k] = ep[k] || 0;
                    mediaEpisodes.all = ep.all || 0;
                    mediaTotal.value = r.data.total;
                    // 有关键词但 0 条 → 拉相近作品推荐（防错字/顺序错）
                    const kw = (mediaKeyword.value || '').trim();
                    if (kw && !(r.data.items || []).length) loadSuggest(kw);
                    else mediaSuggest.value = [];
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

        // 分集格标签：多季作品带 S 前缀（否则跨季同集号会重复显示成多个 E01）；
        // 特辑（无集号）显示 SP；同季同集多版本追加 #n 区分。
        const decorateEpisodes = (eps) => {
            const seasons = new Set(eps.map(e => Math.max(1, Number(e.season) || 1)));
            const multiSeason = seasons.size > 1;
            const spTotal = eps.filter(e => !(Number(e.episode) > 0)).length;
            const counts = new Map();
            for (const e of eps) {
                const k = Math.max(1, Number(e.season) || 1) + '-' + (Number(e.episode) || 0);
                counts.set(k, (counts.get(k) || 0) + 1);
            }
            const seen = new Map();
            let sp = 0;
            for (const e of eps) {
                const season = Math.max(1, Number(e.season) || 1);
                const epno = Number(e.episode) || 0;
                e.__seasonLabel = multiSeason ? 'S' + season : '';
                if (!epno) {
                    sp += 1;
                    e.__epLabel = spTotal > 1 ? 'SP' + sp : 'SP';
                    e.__dupLabel = '';
                    continue;
                }
                e.__epLabel = 'E' + String(epno).padStart(2, '0');
                const k = season + '-' + epno;
                if (counts.get(k) > 1) {
                    const n = (seen.get(k) || 0) + 1;
                    seen.set(k, n);
                    e.__dupLabel = '#' + n;
                } else {
                    e.__dupLabel = '';
                }
            }
        };
        // 分集格悬浮提示：带上文件名，便于在同集多版本间分辨
        const epTitle = (ep) => {
            if (!ep.source_link_id) return '无播放源';
            const sd = selectedMedia.value;
            if (!sd || !sd.__isTv) return '播放该源';
            let t = '播放 ' + (ep.__seasonLabel ? ep.__seasonLabel + ' ' : '') + (ep.__epLabel || '');
            if (ep.source_name) t += '：' + ep.source_name;
            return t;
        };

        const showMediaGroup = (g) => {
            const m = g.representative;
            if (g.episodes && g.episodes.length > 1) {
                if (g.isTv) decorateEpisodes(g.episodes);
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

        // 杜比视界（DV）片源：Chrome/Edge 不支持 DV Profile 5 的 IPT 色彩空间，
        // 浏览器里会偏紫绿。播放时优先自动切到同集非 DV 版本。
        const DV_PAT = /\bDV\b|DoVi|Dolby\s*Vision/i;
        const isDvMedia = (m) => {
            if (!m) return false;
            const q = m.quality || '';
            // quality 是入库时统一提取的画质标签，有值时只信它；
            // 老数据才退到文件名兜底（文件名可能残留 DV 字样但实际已是非 DV 版）
            if (q) return DV_PAT.test(q);
            return DV_PAT.test(m.original_name || '') || DV_PAT.test(m.strm_name || '');
        };
        const findNonDvAlternative = (m) => {
            const eps = (selectedMedia.value && selectedMedia.value.__episodes) || [];
            let cands = eps.filter(x => x.id !== m.id && x.source_link_id && !isDvMedia(x));
            if (!cands.length) return null;
            if (isEpisodeCat(m.category)) {
                // 剧集必须同季同集，不能拿别的集顶替
                const same = cands.filter(x =>
                    (x.season || 1) === (m.season || 1) && (x.episode || 0) === (m.episode || 0));
                if (!same.length) return null;
                cands = same;
            }
            // 优先选画质高的（体积大的通常画质更高），同分取更新的
            cands.sort((a, b) => (Number(b.file_size) || 0) - (Number(a.file_size) || 0)
                || (b.id || 0) - (a.id || 0));
            return cands[0];
        };

        const playMedia = (m) => {
            if (!m.source_link_id) { ElMessage.warning('该条目没有关联的播放源'); return; }
            let target = m;
            if (isDvMedia(m)) {
                const alt = findNonDvAlternative(m);
                if (alt) {
                    target = alt;
                    ElMessage.info('DV 片源浏览器播放会偏色，已自动切换为非 DV 版本');
                } else {
                    ElMessage.warning('该集只有 DV 版本，浏览器播放会偏色，建议用「外部播放器打开」');
                }
            }
            const name = (target.strm_name || target.name || 'video.mp4');
            // 断点续播：有历史且没看完（距结尾 >30s）才跳转
            const hist = historyResume.value[target.id];
            let resume = 0;
            if (hist && hist.duration > 0) {
                const pos = Number(hist.position) || 0;
                if (pos > 5 && pos < hist.duration - HISTORY_RESUME_TAIL) resume = pos;
            }
            // 带 media_id：让后端按这条媒体自己的 play_source 取链（未设置则跟随全局）
            openPlayer(name, `/play/${target.source_link_id}/${encodeURIComponent(name)}?media_id=${target.id}`,
                { mediaId: target.id, resume });
        };

        // 单条媒体播放来源：'' = 跟随全局；'mine' = 自己的转存分享；'original' = 原始来源分享
        const setMediaPlaySource = async (m, val) => {
            if (!m || !m.id) return;
            try {
                const r = await (await fetch(`/api/media/${m.id}/play-source`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ source: val || '' })
                })).json();
                if (r.success) {
                    m.play_source = r.data.play_source;
                    // 同步到同组所有集/源，避免同一作品各集设置不一致
                    if (selectedMedia.value && selectedMedia.value.__episodes) {
                        for (const ep of selectedMedia.value.__episodes) {
                            if (ep.id !== m.id) {
                                fetch(`/api/media/${ep.id}/play-source`, {
                                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                                    body: JSON.stringify({ source: val || '' })
                                }).then(() => { ep.play_source = r.data.play_source; });
                            }
                        }
                    }
                    const label = val ? (val === 'mine' ? '自己的转存分享' : '搜索到的原链接') : '跟随全局设置';
                    ElMessage.success(`播放来源已设为：${label}`);
                } else {
                    ElMessage.error(r.detail || '设置失败');
                }
            } catch (e) { ElMessage.error('设置失败: ' + e.message); }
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

        // 补全封面：分批刮，每批回来就刷新媒体库（海报逐个出现），按钮自身转圈，
        // 不再用全局 loading 遮罩（那会把整个页面压灰，看不出任何进展）。
        const scrapeBusy = ref(false);
        const scrapeProgress = ref({ done: 0, total: 0, ok: 0, fail: 0 });
        const scrapeMissed = ref([]);   // [{id,name}] 本品牌 TMDB 查不到的作品
        const scrapeMissedNames = computed(() => {
            const seen = new Set();
            const out = [];
            for (const m of scrapeMissed.value) {
                const n = (m.name || '').trim();
                if (n && !seen.has(n)) { seen.add(n); out.push(n); }
            }
            return out;
        });
        const SCRAPE_BATCH = 8;         // 每批行数：每批约 8s 内返回，进度可见

        const scrapeAllMedia = async () => {
            try {
                await ElMessageBox.confirm('对媒体库里没有海报的条目批量执行 TMDB 刮削？（需要已配置 Key）', 'TMDB 批量刮削', { type: 'info' });
            } catch { return; }
            scrapeBusy.value = true;
            const exclude = [];
            const missed = [];
            let ok = 0, fail = 0;
            scrapeMissed.value = [];
            try {
                // 先探一批拿总数（第一条请求同时告诉我们要处理多少）
                let remaining = 1;
                scrapeProgress.value = { done: 0, total: 0, ok: 0, fail: 0 };
                while (remaining > 0) {
                    const r = await (await fetch('/api/media/scrape-all', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ limit: SCRAPE_BATCH, exclude_ids: exclude })
                    })).json();
                    if (!r.success) throw new Error(r.detail || '接口返回失败');
                    const d = r.data;
                    const totalGuess = scrapeProgress.value.total || (scrapeProgress.value.done + d.total + d.remaining);
                    ok += d.ok; fail += d.fail;
                    for (const m of (d.missed || [])) { exclude.push(m.id); missed.push(m); }
                    scrapeProgress.value = { done: scrapeProgress.value.done + d.total, total: totalGuess, ok, fail };
                    remaining = d.remaining;
                    if (d.total > 0) { loadMedia(); loadStats(); }
                    if (!d.total) break;  // 保险：没有可处理的条目就停
                }
                scrapeMissed.value = missed;
                if (!ok && !missed.length) ElMessage.info('没有需要刮削的条目（都有海报了）');
                else if (missed.length) {
                    const names = [...new Set(missed.map(m => m.name).filter(Boolean))];
                    ElMessage.warning(`刮削完成：补上 ${ok} 条，${names.length} 部 TMDB 查不到（${names.slice(0, 3).join('、')}${names.length > 3 ? ' 等' : ''}）`);
                } else ElMessage.success(`刮削完成：补上 ${ok} 条封面`);
            } catch (e) {
                ElMessage.error('批量刮削失败: ' + e.message);
            } finally {
                scrapeBusy.value = false;
                await loadMedia(); loadStats();
            }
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
                    aiCfg.chat_model = r.data.chat_model || '';
                    aiCfg.api_key_masked = r.data.api_key_masked;
                    if (!chatModel.value) chatModel.value = aiCfg.chat_model || '';
                }
            } catch (e) { /* ignore */ }
        };

        const saveAiCfg = async (silent = false) => {
            try {
                loading.value = true;
                const r = await (await fetch('/api/ai/config', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ api_url: aiCfg.api_url, api_key: aiCfg.api_key || undefined, model: aiCfg.model, chat_model: aiCfg.chat_model })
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

        // 对话模型：前端本地即时生效，同时持久化到 settings，QQ 机器人共用
        const saveChatModel = async () => {
            try {
                const cfg = (await (await fetch('/api/ai/config')).json());
                if (!cfg.success) return;
                await fetch('/api/ai/config', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        api_url: cfg.data.api_url || '',
                        model: cfg.data.model || '',
                        chat_model: chatModel.value || ''
                    })
                });
                aiCfg.chat_model = chatModel.value || '';
                ElMessage.success(chatModel.value ? `对话模型已切换为 ${chatModel.value}` : '对话模型已恢复跟随默认');
            } catch (e) { ElMessage.error('保存对话模型失败: ' + e.message); }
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

        const toggleAiRenameBox = () => {
            fold.aiRenameBox = !fold.aiRenameBox;
            if (fold.aiRenameBox && !aiCandidates.value.length) loadAiCandidates();
        };

        const openAiTab = () => {
            // 「AI 改名」已并入 AI 中心卡：展开 AI 分组 + AI 中心 + 改名区块，并滚到该卡
            if (isMobile.value || window.innerWidth <= 1024) {
                drawerVisible.value = true;
            } else if (sidebarCollapsed.value) {
                sidebarCollapsed.value = false;
                syncSidebarClass();
            }
            groupOpen.ai = true;
            fold.aiCenter = true;
            fold.aiRenameBox = true;
            localStorage.setItem(GROUP_KEY, JSON.stringify(groupOpen));
            loadAiCandidates();
            nextTick(() => {
                const card = [...document.querySelectorAll('.app-sidebar .card')].find(c =>
                    c.querySelector('h3')?.textContent.includes('AI 中心') && c.offsetParent !== null);
                if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
            });
        };

        // ---------- 播放来源 ----------
        const loadPlaySource = async () => {
            try {
                const r = await (await fetch('/api/play/source')).json();
                if (r.success && r.data) {
                    playSource.value = r.data.source || 'auto';
                    playSourceOptions.value = r.data.options || [];
                }
            } catch (e) { console.error('加载播放来源失败', e); }
        };

        const savePlaySource = async () => {
            try {
                loading.value = true;
                const r = await (await fetch('/api/play/source', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ source: playSource.value })
                })).json();
                if (r.success) {
                    playSource.value = r.data.source;
                    ElMessage.success('播放来源已保存');
                } else ElMessage.error(r.detail || r.message || '保存失败');
            } catch (e) { ElMessage.error('保存失败: ' + e.message); }
            finally { loading.value = false; }
        };

        // ---------- AI 助手聊天 ----------
        const scrollChatToBottom = () => {
            nextTick(() => {
                const el = chatListEl.value;
                if (el) el.scrollTop = el.scrollHeight;
            });
        };

        // 后端 history 里 plan 是单独的表，这里按消息里的 plan_id 关联计划，渲染成计划卡
        let _chatSig = '';
        const mergeChatHistory = (data) => {
            const plans = {};
            (data.plans || []).forEach(p => { plans[p.id] = p; });
            const msgs = (data.messages || []).map(m => {
                const row = { role: m.role, content: m.content, plan: null };
                if (m.plan_id && plans[m.plan_id]) {
                    let pj = {};
                    try { pj = JSON.parse(plans[m.plan_id].plan_json || '{}'); } catch (e) { pj = {}; }
                    row.plan = {
                        id: plans[m.plan_id].id,
                        intent: plans[m.plan_id].intent,
                        summary_lines: pj.summary_lines || [],
                        status: plans[m.plan_id].status,
                    };
                }
                return row;
            });
            // 轮询刷新时内容没变就不重绘，避免滚动位置被拉回底部
            const sig = msgs.map(m => `${m.role}:${m.content}:${m.plan ? m.plan.status : ''}`).join('\n');
            if (sig === _chatSig) return;
            _chatSig = sig;
            chatMessages.value = msgs;
            scrollChatToBottom();
        };

        const loadChatHistory = async () => {
            try {
                const r = await (await fetch(`/api/ai/chat/history?session_id=${encodeURIComponent(chatSessionId.value)}`)).json();
                if (r.success && r.data) mergeChatHistory(r.data);
            } catch (e) { console.error('加载会话历史失败', e); }
        };

        const clearChatHistory = async () => {
            try {
                await ElMessageBox.confirm('清空当前会话的全部聊天记录？', '清空对话', { type: 'warning' });
                const r = await (await fetch(`/api/ai/chat/history?session_id=${encodeURIComponent(chatSessionId.value)}`, { method: 'DELETE' })).json();
                if (r.success) { chatMessages.value = []; ElMessage.success('已清空'); }
                else ElMessage.error(r.detail || '清空失败');
            } catch (e) { if (e !== 'cancel') ElMessage.error('清空失败: ' + e.message); }
        };

        const sendChat = async () => {
            const text = (chatInput.value || '').trim();
            if (!text || chatBusy.value) return;
            chatBusy.value = true;
            chatInput.value = '';
            chatMessages.value.push({ role: 'user', content: text, plan: null });
            scrollChatToBottom();
            try {
                const r = await (await fetch('/api/ai/chat', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ message: text, session_id: chatSessionId.value, model: chatModel.value || null })
                })).json();
                if (!r.success) { ElMessage.error(r.detail || '发送失败'); return; }
                const d = r.data || {};
                const msg = { role: 'assistant', content: d.reply || '', plan: null };
                if (d.plan && d.plan.id) {
                    msg.plan = { id: d.plan.id, intent: d.intent, summary_lines: d.plan.summary_lines || [], status: 'pending' };
                }
                chatMessages.value.push(msg);
            } catch (e) {
                ElMessage.error('发送失败: ' + e.message);
            } finally {
                chatBusy.value = false;
                scrollChatToBottom();
            }
        };

        const confirmChatPlan = async (planId, ok) => {
            if (!planId) return;
            try {
                const r = await (await fetch('/api/ai/chat/confirm', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ plan_id: planId, confirm: !!ok })
                })).json();
                if (!r.success) { ElMessage.error(r.detail || '操作失败'); return; }
                const d = r.data || {};
                const target = chatMessages.value.find(m => m.plan && m.plan.id === planId);
                if (target) target.plan.status = ok ? 'done' : 'rejected';
                chatMessages.value.push({ role: 'assistant', content: d.reply || (ok ? '已执行' : '已取消'), plan: null });
                if (ok && d.executed) { loadLinks(); loadMedia(); loadStrmFiles(); }
                scrollChatToBottom();
            } catch (e) { ElMessage.error('操作失败: ' + e.message); }
        };

        // ---------- QQ 机器人 ----------
        const loadQqStatus = async () => {
            try {
                const r = await (await fetch('/api/qq/status')).json();
                if (r.success && r.data) Object.assign(qqStatus, r.data);
            } catch (e) { console.error('加载 QQ 状态失败', e); }
        };

        const getQqQrcode = async () => {
            try {
                qqBusy.value = true;
                const r = await (await fetch('/api/qq/qrcode', { method: 'POST' })).json();
                if (r.success && r.data) {
                    qqQrcode.value = r.data.qrcode || '';
                    qqTaskId.value = r.data.task_id || '';
                    qqQrcodeStatus.value = 'waiting';
                    qqQrcodeMessage.value = '';
                    startQqCheck();
                } else ElMessage.error(r.detail || '获取二维码失败');
            } catch (e) { ElMessage.error('获取二维码失败: ' + e.message); }
            finally { qqBusy.value = false; }
        };

        const startQqCheck = () => {
            if (qqCheckInterval) clearInterval(qqCheckInterval);
            qqCheckInterval = setInterval(async () => {
                try {
                    const url = `/api/qq/qrcode/status?task_id=${encodeURIComponent(qqTaskId.value)}`;
                    const r = await (await fetch(url)).json();
                    if (r.success && r.data) {
                        qqQrcodeStatus.value = r.data.status || '';
                        qqQrcodeMessage.value = r.data.message || '';
                        if (r.data.status === 'done') {
                            clearInterval(qqCheckInterval);
                            ElMessage.success('QQ 机器人绑定成功');
                            await loadQqStatus();
                        } else if (['expired', 'error', 'failed'].includes(r.data.status)) {
                            clearInterval(qqCheckInterval);
                        }
                    }
                } catch (e) { /* ignore */ }
            }, 2000);
        };

        const unbindQq = async () => {
            try {
                await ElMessageBox.confirm('解绑 QQ 机器人？会清掉凭据并断开网关。', '解绑', { type: 'warning' });
                qqBusy.value = true;
                const r = await (await fetch('/api/qq/unbind', { method: 'POST' })).json();
                if (r.success) {
                    qqQrcode.value = ''; qqQrcodeStatus.value = ''; qqQrcodeMessage.value = '';
                    await loadQqStatus();
                    ElMessage.success('已解绑');
                } else ElMessage.error(r.detail || '解绑失败');
            } catch (e) { if (e !== 'cancel') ElMessage.error('解绑失败: ' + e.message); }
            finally { qqBusy.value = false; }
        };

        const testQq = async () => {
            try {
                qqBusy.value = true;
                const r = await (await fetch('/api/qq/test', { method: 'POST' })).json();
                if (r.success) ElMessage.success(r.data && r.data.message ? r.data.message : '测试消息已发送');
                else ElMessage.error(r.detail || '发送失败');
            } catch (e) { ElMessage.error('发送失败: ' + e.message); }
            finally { qqBusy.value = false; }
        };

        // 快捷处理卡里的「转存/整理设置」按钮：定位到「入库与整理」分组里的转存与整理卡
        const openTransCfg = () => {
            if (isMobile.value || window.innerWidth <= 1024) {
                drawerVisible.value = true;
            } else if (sidebarCollapsed.value) {
                sidebarCollapsed.value = false;
                syncSidebarClass();
            }
            groupOpen.ingest = true;
            fold.transCfg = true;
            localStorage.setItem(GROUP_KEY, JSON.stringify(groupOpen));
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
        watch([autoOrganize, shareAsFolder, keepSource, strmUpload115, ownShareTransfer, selectedTargetCid, selectedLibraryCid, selectedStrmUploadCid], () => {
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
                    own_share_transfer: ownShareTransfer.value,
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
            // 首屏并行拉取：互不依赖的请求一起发，避免 18 个串行 await 把耗时叠加
            await checkAuthStatus();
            const batch = [
                loadStats(), loadLinks(), loadRecent(), loadStrmFiles(), loadStrmMode(), loadMedia(),
                loadDavServer(), loadDavConns(), loadAiCfg(), loadTmdbCfg(), loadPlaySource(),
                loadQqStatus(), loadChatHistory(), loadLibraryCfg(), loadVioMonitor(),
                loadPansouCfg(), loadDrama(), loadHistory(), loadDramaNotify(),
            ];
            if (authStatus.logged_in) batch.push(loadDirectoryTree(), loadMyShares());
            loadDiskInfo();
            loadPlayCache();
            await Promise.all(batch);
            cfgLoaded.value = true;   // 配置回填完成，放开 watch 自动持久化
            syncSidebarClass();
            setInterval(loadStats, 10000);
            // QQ 与 Web 共用会话：停留在聊天页时每 12 秒拉一次，接收 QQ 侧新消息
            setInterval(() => {
                if (activeTab.value === 'chat' && !chatBusy.value
                    && !document.hidden) loadChatHistory();
            }, 12000);
        });

        return {
            activeTab, goTab, loading, isMobile, fold, toggleFold, themeDark, toggleTheme,
            groupOpen, toggleGroup,
            sidebarCollapsed, drawerVisible, toggleSidebar, openDrawer,
            authStatus, userName, stats, statsCollapsed,
            qrcodeImage, qrcodeStatus, qrcodeMessage, qrcodeStatusText, qrcodeStatusType,
            cookieInput,
            pasteText, selectedTargetCid, directoryTree, autoOrganize, selectedLibraryCid, recentLinks,
            shareAsFolder, keepSource, strmUpload115, selectedStrmUploadCid,
            ownShareTransfer, strmProbeEnabled, strmProbeIntervalMin, strmProbeBusy, strmProbeMsg, probeStrmNow,
            diskBusy, diskMsg, diskInfo, diskEnabled, diskIntervalHour, diskUploadKeep, diskLogMaxMb,
            diskCloudTmp, hasCloudTmp,
            diskInfoCleanable, playCacheEnabled, playCacheInfo, humanSize,
            loadDiskInfo, saveDiskSettings, runDiskClean, loadPlayCache, savePlayCache, clearPlayCache,
            // 追剧日历
            dramaList, dramaBusy, dramaNewTitle, dramaNewSeason, dramaNewWeekday, dramaNewTotal,
            dramaNotify, loadDramaNotify, saveDramaNotify,
            loadDrama, addDrama, checkDrama, toggleDrama, refreshDrama, removeDrama, setDramaWeekday, dramaPct,
            // 通用目录浏览选择器
            dirPicker, cidLabel, openDirPicker, onDirNodeClick, confirmDirPicker, dirTreeLoad,
            transCfgDirty, saveTransCfg,
            links, totalLinks, currentPage, pageSize, filterStatus, linkSelection, mobileChecked,
            strmFiles, strmMode, strmModeEdit, externalBaseUrl, strmUploadCidText,
            mediaItems, mediaCategory, mediaKeyword, mediaCounts, mediaEpisodes, mediaTotal,
            mediaSuggest, suggestBusy, loadSuggest, pickSuggest,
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
            playLink, playLinkByName, openPlayer, closePlayer, playMedia, setMediaPlaySource, isDvMedia,
            playerVisible, playerUrl, playerTitle,
            loadMedia, scanMedia, showMediaDetail, showMediaGroup, playMedia, removeMedia, aiRenameOne,
            epTitle,
            scrapeMediaOne, scrapeAllMedia, reclassifyMedia, scrapeBusy, scrapeProgress, scrapeMissed, scrapeMissedNames, loadTmdbCfg, saveTmdbCfg, testTmdb,
            saveDavServer, saveDavEnabled, addDavConn, removeDavConn, testDavConn, browseDavConn, browseDavPath, parentPath, joinDavPath, downloadDavFile,
            saveAiCfg, loadAiModels, testAi, loadAiCandidates, runAiRename, openAiTab, openTransCfg, saveChatModel, toggleAiRenameBox,
            // 播放来源
            playSource, playSourceOptions, playSourceLabel, playSourceHint, loadPlaySource, savePlaySource,
            // 播放历史 / 断点续播
            historyList, historyBusy, historyMeta, loadHistory, openHistory, removeHistory, clearHistory,
            videoEl, epGridEl, onVideoLoaded, onVideoTimeUpdate, flushProgress, onVideoEnded, onPlayerClosed, reportProgress,
            // AI 助手聊天
            chatMessages, chatInput, chatBusy, chatSessionId, chatListEl, chatModel,
            sendChat, confirmChatPlan, loadChatHistory, clearChatHistory,
            // QQ 机器人
            qqStatus, qqQrcode, qqQrcodeStatus, qqQrcodeMessage, qqQrcodeStatusText, qqQrcodeStatusType, qqBusy,
            loadQqStatus, getQqQrcode, unbindQq, testQq,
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
