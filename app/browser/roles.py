"""站点常量集中定义（均已实测）。

把这些字符串集中一处，避免业务代码里散落魔法值。
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# 站点 Host
# ---------------------------------------------------------------------------
COMPASS_HOST = "https://compass.jinritemai.com"      # 罗盘
QIANCHUAN_HOST = "https://business.oceanengine.com"  # 千川（EBP）

# ---------------------------------------------------------------------------
# 罗盘 API 路径（相对 COMPASS_HOST）
# ---------------------------------------------------------------------------
COMPASS_API_PRODUCT_CARD_LIST = (
    "/compass_api/shop/product_card/channel_product/channel_product_card_list"
)
COMPASS_API_ENTITY_BY_REF = "/compass_api/shop/common/market/entity_by_ref"

# 罗盘常访问的页面（用于建立同源上下文 / 登录判断）
COMPASS_PRODUCT_LIST_URL = "https://compass.jinritemai.com/shop/merchandise-traffic"

# 罗盘登录判断：登录后页面含「商品卡列表」，未登录会是扫码/登录页。
COMPASS_LOGIN_MARKER = "商品卡列表"

# ---------------------------------------------------------------------------
# 千川 API 路径（相对 QIANCHUAN_HOST）
# ---------------------------------------------------------------------------
QIANCHUAN_API_GLOBAL_INFO = "/api/ebp/ebp_info/get_global_info"    # 登录校验
QIANCHUAN_API_ROI2_AD_LIST = "/api/ebp/promotion/ecp/get_roi2_ad_list"  # 取数

# 千川登录判定口径：get_global_info 返回 code == 0 且 data.coreUser 存在。
QIANCHUAN_LOGIN_CODE_OK = 0
QIANCHUAN_LOGIN_USER_KEY = "coreUser"
