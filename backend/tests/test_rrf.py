from app.services.search_service import reciprocal_rank_fusion


def test_item_first_in_every_list_scores_one():
    fused = reciprocal_rank_fusion([[1, 2, 3], [1, 3]])
    assert fused[1] == 1.0
    assert fused[3] > fused[2]  # appears in both lists


def test_single_list_keeps_order_and_scale():
    fused = reciprocal_rank_fusion([[7, 8, 9]])
    assert fused[7] == 1.0 > fused[8] > fused[9] > 0


def test_empty():
    assert reciprocal_rank_fusion([]) == {}
